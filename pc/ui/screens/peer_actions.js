// 공유 접수는 원본 PC만 변경한다. 요청 종류와 입력 필드는 dgpc.peer_actions.ACTIONS에 대응한다.
import { won } from '/web/fees.js';
import { PAY, STATUS, api, boot, btn, chip, grid, h, kst, modal, pagehead, reasonFields, toast } from '../core.js';

const labels = {
  SCHEDULE: '일정 변경', DONG: '담당 동 이관', PAYMENT: '수납 기록', REFUND: '환불 신청', CANCEL: '접수 취소',
  DISPATCH_FIX: '배차 정정 요청', COLLECTION_FIX: '수거 정정 요청', PAYMENT_FIX: '수납 정정 요청', REFUND_FIX: '환불 정정 요청',
};
const states = { QUEUED: ['전송 대기', 'neutral'], PENDING: ['검토 대기', 'warn'], APPROVED: ['승인', 'ok'],
  REJECTED: ['반려', 'bad'], CONFLICT: ['충돌', 'bad'] };
// 지정 동 bootstrap은 수납 방법을 제공하지 않는다. 요청에는 payments.PAY_METHODS의 값만 보낸다.
const payMethods = ['현장 카드', '현장 현금', '가상계좌', '무통장 입금', '스티커 구매', '기타'];
const writers = ['ADMIN', 'INTAKE', 'DONG'];
const manual = (kind) => kind.endsWith('_FIX');
const field = (label, control) => h('label', { class: 'f' }, label, control);
const input = (name, attrs = {}) => h('input', { name, class: 'fill', maxlength: 200, autocomplete: 'off', ...attrs });
const option = (value, text) => h('option', { value }, text);

export function inPeerDong(dong) {
  return boot?.me?.role !== 'DONG' || boot.dongs.some((d) => d.name === dong && boot.me.dong_ids?.includes(d.id));
}

function hasHistory(r) {
  return !!(r.completed_at || ['DONE', 'PARTIAL', 'NOT_COLLECTED', 'ON_HOLD'].includes(r.status) ||
    r.items?.some((i) => i.qty_collected > 0) || r.paid_total || r.refunds?.length);
}

function available(kind, r) {
  switch (kind) {
    case 'SCHEDULE': return !['DONE', 'CANCELLED'].includes(r.status);
    case 'CANCEL':
    case 'PAYMENT': return r.status !== 'CANCELLED';
    case 'REFUND': return r.paid_total > 0;
    default: return true;
  }
}

function cancelNotice(record) {
  const paid = record.paid_total > 0 ? ' 납부 기록 ' + won(record.paid_total) + '은 그대로 남습니다. 원본 PC에서 환불 여부를 확인하세요.' : '';
  return h('p', { class: 'notice warn' }, '승인하면 원본 접수가 취소되고 현재 배정이 해제됩니다. 기존 수거·수납 이력은 보존합니다.' + paid);
}

function actionFields(kind, record) {
  const nodes = [], controls = {};
  const add = (name, label, el) => { controls[name] = el; nodes.push(field(label, el)); };
  const required = { required: true };
  if (kind === 'SCHEDULE' || kind === 'CANCEL') {
    const schedule = kind === 'SCHEDULE';
    if (schedule) add('planned_date', '바꿀 수거 예정일', input('planned_date', { type: 'date', ...required }));
    else nodes.push(cancelNotice(record));
    const reason = reasonFields(schedule ? boot.postpone_codes : boot.cancel_codes, schedule ? '변경 사유' : '취소 사유');
    reason.sel.name = 'code'; reason.sel.required = true;
    reason.txt.name = schedule ? 'text' : 'reason'; reason.txt.maxLength = 200;
    controls.code = reason.sel; controls[reason.txt.name] = reason.txt;
    nodes.push(...reason.nodes);
  } else if (kind === 'DONG') {
    const targets = boot.dongs.filter((d) => d.active !== false && d.name !== record.dong);
    // 동 담당 계정에는 자기 동 목록만 내려온다. 이관할 다른 동의 정식 이름도 입력할 수 있다.
    add('dong', '옮길 행정동', input('dong', { list: 'peer-target-dongs', maxlength: 20, ...required }));
    nodes.push(h('datalist', { id: 'peer-target-dongs' }, targets.map((d) => option(d.name, d.name))));
    add('reason', '이관 사유', input('reason', required));
  } else if (kind === 'PAYMENT' || kind === 'REFUND') {
    const pay = kind === 'PAYMENT';
    add('amount', pay ? '납부 금액 (원)' : '환불 금액 (원)', input('amount', {
      type: 'number', min: 1, max: pay ? 1000000000 : Math.min(1000000000, record.paid_total), step: 1, ...required,
    }));
    if (pay) {
      const methods = boot.settings.pay_methods || payMethods;
      add('method', '납부 방법', h('select', { name: 'method', ...required }, option('', '(방법 선택)'), methods.map((m) => option(m, m))));
      add('paid_on', '납부일', input('paid_on', { type: 'date', value: boot.today, ...required }));
      add('receipt_ref', '영수증 번호 (선택)', input('receipt_ref', { maxlength: 40 }));
    } else {
      nodes.push(h('p', { class: 'small muted' }, '승인하면 원본 PC에 환불 신청이 등록됩니다. 결재와 지급은 환불 화면에서 진행합니다.'));
      add('note', '환불 사유', input('note', required));
    }
  } else {
    nodes.push(h('p', { class: 'small muted' }, '원본 담당자가 기존 업무 화면에서 이력을 확인해 정정하고 처리 완료를 기록합니다.'));
    add('note', '정정 요청 내용', input('note', required));
  }
  return { nodes, values() {
    for (const el of Object.values(controls)) {
      if (!el.reportValidity() || (el.required && !el.value.trim())) { el.focus(); throw new Error('필수 항목과 입력 범위를 확인하세요.'); }
    }
    const data = Object.fromEntries(Object.entries(controls).map(([k, el]) => [k, k === 'amount' ? el.valueAsNumber : el.value.trim()]));
    if (data.code === 'OTHER' && !(data.text || data.reason)) { controls[kind === 'CANCEL' ? 'reason' : 'text'].focus(); throw new Error('기타 사유를 적어 주세요.'); }
    if (kind === 'SCHEDULE' && data.planned_date === record.planned_date) throw new Error('현재 예정일과 다른 날짜를 선택하세요.');
    if (kind === 'DONG' && data.dong === record.dong) throw new Error('현재 담당 동과 다른 동을 입력하세요.');
    return data;
  } };
}

// 모달을 연 접수·로그인이 아직 유효한 동안만 쓴다. 늦은 응답이나 오류가 새 화면의 알림으로 넘어가지 않게 한다.
async function submit(path, body, ctx) {
  if (!ctx.current()) return null;
  try {
    const result = await api('peer/' + path, { method: 'POST', body, _prefsOwner: ctx.session });
    return ctx.current() ? result : null;
  } catch (e) { if (ctx.current()) throw e; return null; }
}

export function requestCard(record, ctx) {
  if (record.origin_conflict || !inPeerDong(record.dong) || !writers.includes(boot.me.role)) return null;
  const message = h('p', { class: 'msg', role: 'status' });
  async function compose() {
    if (!ctx.current()) return;
    const choices = Object.keys(labels).filter((k) => available(k, record));
    const kind = h('select', { name: 'action' }, option('', '(요청 종류 선택)'),
      ...[false, true].map((fix) => h('optgroup', { label: fix ? '기존 이력 정정' : '원본 업무 변경' },
        choices.filter((k) => manual(k) === fix).map((k) => option(k, labels[k])))));
    const fields = h('div');
    let form;
    kind.onchange = () => {
      form = kind.value ? actionFields(kind.value, record) : null;
      fields.replaceChildren(...(form?.nodes || []));
    };
    const result = await modal({ title: '변경 요청 작성', ok: '요청 보내기', owner: ctx.session, enterSubmit: false,
      body: [h('p', {}, [record.receipt_no, record.dong, record.source_label].filter(Boolean).join(' · ')),
        field('요청 종류', kind), fields],
      onOk: async () => {
        if (!ctx.current()) return null;
        if (!form) { kind.focus(); throw new Error('요청 종류를 선택하세요.'); }
        const body = { peer_id: record.peer_id, id: record.id, action: kind.value, data: form.values() };
        return submit('action', body, ctx);
      } });
    if (result && ctx.current()) message.textContent = (result.label || labels[result.action] || '변경 요청') + ' · 원본 PC로 전송 대기 중입니다.';
  }
  return h('section', { class: 'card' }, h('h2', {}, '원본 PC에 변경 요청'),
    h('p', {}, record.status === 'CANCELLED' ? '취소된 접수입니다. 남아 있는 수거·수납 이력은 정정을 요청할 수 있습니다.'
      : hasHistory(record) ? '기존 기록을 고칠 때는 해당 업무의 정정 요청을 선택하세요. 접수 자체를 취소하려면 접수 취소를 선택하세요.'
      : '담당자가 요청을 검토하고 승인하면 원본 PC에서 처리합니다.'),
    h('div', { class: 'row' }, btn('변경 요청 작성', compose, 'primary'), h('a', { href: '#/peer/sent' }, '보낸 요청')), message);
}

function requestSummary(a) {
  const d = a.data || {};
  const code = (a.action === 'CANCEL' ? boot.cancel_codes : boot.postpone_codes)?.[d.code] || d.code;
  return [d.planned_date, d.dong, d.amount != null ? won(d.amount) : '', d.method, d.paid_on,
    d.receipt_ref && '영수증 ' + d.receipt_ref, code, d.text, d.reason, d.note].filter(Boolean).join(' · ');
}

function currentSummary(a) {
  const c = a.current;
  if (!c) return '—';
  return [c.dong, STATUS[c.status] || c.status, c.planned_date || '예정일 없음', '납부 ' + won(c.paid_total || 0),
    PAY[c.pay_status], c.req_ver != null ? '접수 버전 ' + c.req_ver : ''].filter(Boolean).join(' · ');
}

function decisionNote(a) {
  const result = a.result || {};
  return [a.reason, result.field_notice_needed && '수거팀에 취소 통보 필요', result.refund_needed && '납부액 환불 확인 필요',
    result.refund_case && '환불 신청 등록', result.pay_status && PAY[result.pay_status], a.decided_by].filter(Boolean).join(' · ');
}

export function actionInbox(tab, ctx) {
  const incoming = tab === 'inbox';
  const out = h('div', { 'aria-live': 'polite' });
  const nav = h('nav', { class: 'row', 'aria-label': '업무 요청함' },
    h('a', { href: '#/peer/inbox', 'aria-current': incoming ? 'page' : null }, '받은 요청'), ' · ',
    h('a', { href: '#/peer/sent', 'aria-current': !incoming ? 'page' : null }, '보낸 요청'));
  let seq = 0;
  async function decide(a, approve) {
    if (!ctx.current()) return;
    const ok = approve ? (a.auto ? '승인' : '처리 완료 기록') : '반려';
    const reason = input('reason', { required: !approve });
    const result = await modal({ title: a.label || labels[a.action], ok, danger: !approve || a.action === 'CANCEL',
      owner: ctx.session, enterSubmit: false, body: [h('p', {}, a.receipt_no + ' · ' + requestSummary(a)),
        h('p', {}, '현재 원본 · ' + currentSummary(a)), approve && a.action === 'CANCEL' ? cancelNotice(a.current) : null,
        h('p', {}, !approve ? '요청자에게 반려 사유를 전달합니다.' : a.auto ? '승인하면 이 PC의 원본에 반영합니다.'
          : '기존 업무 화면에서 이력을 확인하고 직접 정정한 뒤 처리 완료를 기록하세요.'),
        field(approve ? '처리 메모 (선택)' : '반려 사유', reason)],
      onOk: () => {
        if (!approve && !reason.value.trim()) { reason.focus(); throw new Error('반려 사유를 입력하세요.'); }
        return submit('decision', { action_id: a.id, approve, reason: reason.value.trim() }, ctx);
      } });
    if (!result || !ctx.current()) return;
    toast(result.status === 'CONFLICT' ? result.reason || '원본 변경으로 충돌했습니다.' : (states[result.status]?.[0] || ok) + ' 결과를 기록했습니다.');
    await load();
  }
  function row(a) {
    const [status, style] = states[a.status] || [a.status, 'neutral'];
    const duplicate = a.origin_conflict || a.current?.origin_conflict;
    const permitted = incoming && a.status === 'PENDING' && a.current && inPeerDong(a.current.dong) &&
      writers.includes(boot.me.role) && a.roles?.includes(boot.me.role) && Object.hasOwn(labels, a.action);
    const buttons = permitted ? h('div', { class: 'row' },
      !duplicate && !a.stale && !a.conflict ? btn(a.auto ? '승인' : '처리 완료 기록', () => decide(a, true), 'small primary') : null,
      btn('반려', () => decide(a, false), 'small')) : null;
    const rid = encodeURIComponent(a.request_id);
    const href = incoming ? (boot.me.role === 'DONG' ? '#/dongs/' : '#/request/') + rid : '#/peer/' + encodeURIComponent(a.peer_id) + ',' + rid;
    return h('tr', {}, h('td', {}, h('a', { href }, a.receipt_no || a.request_id),
      h('div', { class: 'small muted' }, a.dong, ' · ', a.actor),
      h('div', { class: 'small muted', title: a.peer_id }, incoming ? '요청 PC ' : '원본 PC ', a.peer_label || a.peer_id?.slice(0, 12))),
      h('td', {}, h('strong', {}, a.label || labels[a.action]), h('div', {}, requestSummary(a))),
      incoming ? h('td', {}, currentSummary(a)) : null,
      h('td', {}, chip(a.status === 'APPROVED' && !a.auto ? '처리 완료' : status, style),
        duplicate ? h('div', {}, '원본 중복 확인 필요') : a.stale ? h('div', {}, '요청 후 원본 변경') : null,
        h('div', {}, decisionNote(a)), h('div', { class: 'small muted' }, kst(a.updated_at))),
      incoming ? h('td', {}, buttons) : null);
  }
  async function load() {
    if (!ctx.current()) return;
    const my = ++seq;
    out.setAttribute('aria-busy', 'true');
    out.replaceChildren(h('p', { role: 'status' }, '요청을 불러오는 중…'));
    try {
      const res = await ctx.read('peer/actions');
      if (my !== seq || !ctx.current()) return;
      const rows = res.actions.filter((a) => a.direction === (incoming ? 'in' : 'out') && inPeerDong(a.dong)
        && (!incoming || !a.current || inPeerDong(a.current.dong)));
      out.replaceChildren(grid(['접수번호 · 요청자', '요청 내용', ...(incoming ? ['현재 원본'] : []), '처리 상태', ...(incoming ? ['처리'] : [])],
        rows.map(row), { empty: incoming ? '받은 요청이 없습니다.' : '보낸 요청이 없습니다.' }));
    } catch (e) {
      if (my === seq && ctx.current()) out.replaceChildren(h('p', { class: 'notice bad', role: 'alert' }, e.message, ' ', btn('다시 시도', load, 'small')));
    } finally { if (my === seq && ctx.current()) out.removeAttribute('aria-busy'); }
  }
  const view = h('div', {}, pagehead('업무 요청함', h('a', { href: '#/peer' }, '다른 PC 접수 목록으로')),
    h('div', { class: 'gridbar' }, nav, h('span', { class: 'grow' }), btn('새로 고침', load, 'small')), out);
  setTimeout(load, 0);
  return view;
}
