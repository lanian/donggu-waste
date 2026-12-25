// PC 화면: 일일 마감
import { won } from '/web/fees.js';
import { ACTION, ENTITY, IDLE_RESET_MS, PAY, STATUS, afterWork, api, boot, btn, canOpen, cell, chip, confirmDlg, h, kst, modal, pagehead, post, postOnce, sortable, statusChip, toast, workEnd, wrap } from '../core.js';
import { refreshBadges } from './home.js';
import { unloadCard } from './settings.js';
import { recoveryCounts, recoveryTags } from './team_recovery.js';

const closeT0 = {}, closeSeen = {};

const receiptStates = {
  PENDING: ['본청 수신 대기', 'info'],
  AWAITING_FIGURES: ['집계 수신 중', 'warn'],
  CONFIRMED: ['양쪽 서명 확인', 'ok'],
  LOCAL_ONLY: ['동 보관 중', 'neutral'],
  MISSING: ['복구 누락 확인 필요', 'warn'],
  CONFLICT: ['같은 회차 내용 불일치', 'warn'],
  INVALID: ['보관한 확인증 서명 확인 필요', 'warn'],
  LEGACY: ['확인증 발급 전 마감', 'neutral'],
  NO_ROUND: ['확인할 마감 없음', 'neutral'],
  UNSUPPORTED: ['상대 PC 업데이트 필요', 'warn'],
  UNREACHABLE: ['연결되지 않아 미확인', 'warn'],
};

// 본청이 연결되지 않은 동 PC를 확인하지 못하고 사유로 마감한 회차의 표시(서버 peer_close.unchecked_text와 같은 글)
const uncheckedText = (u) => `동 자료 미확인: ${u.peers.map((p) => p.label).join(', ')} · ${u.reason}`;
const lastSeen = (at) => at ? `마지막 연결 ${kst(at)}` : '최근 30일 안에 연결된 기록 없음';
const uncheckedList = (peers) => h('ul', {}, ...peers.map((u) => h('li', {}, `${u.label} (${u.group}) · ${lastSeen(u.last_ok)} · `,
  !u.received ? '받은 자료가 없어 합계에서 빠집니다' : `${u.checked_at ? kst(u.checked_at) + '에 받은 ' : ''}${u.seq ? `${u.seq}회차 마감` : '마감 전'} 숫자를 합계에 씁니다`)));

function roundNumbers(numbers) {
  const rounds = [...new Set(numbers)].sort((a, b) => a - b);
  const ranges = [];
  for (let i = 0; i < rounds.length; i++) {
    const first = rounds[i];
    while (rounds[i + 1] === rounds[i] + 1) i++;
    ranges.push(first === rounds[i] ? `${first}회차` : `${first}~${rounds[i]}회차`);
  }
  return ranges.join(', ');
}

function closeReceiptPanel(peer, archived = false, last = null) {
  const report = peer.receipt_status;
  if (!report?.entries || (archived && !report.entries.length)) return null;
  const emptyText = !peer.hq && report.local_round > 0 ?
    `동 장부 최근 ${report.local_round}회차 · 본청 PC 연결 대기` : '확인증을 대조할 지점이 없습니다.';
  const rows = report.entries.map((entry) => {
    const [label, tone] = receiptStates[entry.state] || ['수신 상태 확인 필요', 'warn'];
    const signed = entry.state === 'INVALID' ? h('td', {}, '검증 보류') :
      h('td', {}, entry.confirmed_round > 0 ? `최근 ${entry.confirmed_round}회차` : '서명 기록 없음',
        entry.confirmed_rounds?.length > 1 ? h('div', { class: 'small muted' }, roundNumbers(entry.confirmed_rounds)) : null);
    const issues = [
      ['동 장부 누락', entry.missing_rounds],
      ['내용 불일치', entry.conflict_rounds],
      [archived || entry.state === 'LOCAL_ONLY' ? '동 보관' : '수신 대기', entry.pending_rounds],
    ];
    return h('tr', {},
      h('th', { scope: 'row' }, entry.label,
        entry.dong && !entry.label.includes(entry.dong) ? h('div', { class: 'small muted' }, entry.dong) : null),
      h('td', {}, entry.local_round > 0 ? `${entry.local_round}회차` : peer.hq ? '수신 기록 없음' : '마감 전'),
      signed,
      h('td', {}, chip(label, tone),
        ...issues.filter(([, rounds]) => rounds?.length).map(([reason, rounds]) =>
          h('div', { class: 'small' }, `${reason} ${roundNumbers(rounds)}`))));
  });
  const note = archived ? `${peer.scope} 장부에 보관된 확인 이력입니다.` : '동 장부의 마감 회차와 본청이 수신 서명한 회차를 대조합니다.';
  return h('section', { class: 'card close-receipts', 'aria-label': '마감 확인증', tabindex: archived ? -1 : null },
    h('h2', {}, '마감 확인증'),
    h('p', {}, `수거일 ${peer.work_date} · ${note}`),
    peer.hq && last?.unchecked ? h('p', { class: 'notice warn' }, `본청 ${last.seq}회차 · ${uncheckedText(last.unchecked)}`) : null,
    rows.length ? h('div', { class: 'tablewrap' }, h('table', { class: 'grid' },
      h('thead', {}, h('tr', {}, ...[archived ? '확인 지점' : '상대 지점', peer.hq ? '본청이 받은 동 집계' : '동 장부 최근 회차', '본청 수신 서명', '확인 상태'].map((name) => h('th', { scope: 'col' }, name)))),
      h('tbody', {}, ...rows))) : h('p', { class: 'empty' }, emptyText));
}

function sharedClosePanel(peer, refresh, reviewing, reasonField) {
  const figures = (f) => f ? h('div', {},
    h('div', {}, `접수 ${f.total}건 · 완료 ${f.done}건 · 미처리 ${f.open}건 · 이월 ${f.carried}건 · 취소 ${f.cancelled}건`),
    h('div', { class: 'muted small' }, `부과 ${won(f.levied)} · 수납 ${won(f.paid)} · 수납 확인 ${f.pay_attention}건`),
    f.refund_due_n || f.refund_paid_n ? h('div', { class: 'small' },
      `환불 대기 ${f.refund_due_n}건 ${won(f.refund_due)} · 지급 ${f.refund_paid_n}건 ${won(f.refund_paid)}`) : null) : '—';
  const rows = peer.sources.map((s) => h('tr', {},
    h('th', { scope: 'row' }, s.label, h('div', { class: 'muted small' }, s.group)),
    h('td', {}, chip(s.reason, ['CLOSED', 'NONE', 'TRANSFERRED'].includes(s.status) ? 'ok' : 'warn'),
      s.status === 'WAITING' || s.away ? h('div', { class: 'small' }, lastSeen(s.last_ok)) : null,
      s.seq ? h('div', { class: 'small' }, `${s.seq}회차 · ${s.confirmed ? '확정 완료' : '담당자 기록'} · ${kst(s.closed_at)}`) : null),
    h('td', {}, s.received_date || '미수신', h('div', { class: 'muted small' },
      s.checked_at ? `최근 확인 ${kst(s.checked_at)}` : s.last_sync_at ? `다른 날짜 최근 확인 ${kst(s.last_sync_at)}` : '확인 전')),
    h('td', {}, figures(s.live || s.figures),
      s.live ? h('details', {}, h('summary', {}, '수정 전 마감 숫자'), figures(s.figures)) : null)));
  const held = peer.blockers.filter((b) => !b.by.length);
  const blocked = peer.hq && (held.length > 0 || peer.duplicates > 0);
  const reasonHint = held.some((b) => b.status === 'WAITING') ? h('p', { class: 'small' }, '연결이 10분 넘게 되지 않으면 사유를 적고 마감할 수 있습니다.') : null;
  return h('section', { class: 'card', 'aria-label': '동별 공유 마감' },
    h('div', { class: 'row' }, h('h2', {}, '동별 공유 마감'),
      btn('수신 상태 새로고침', wrap(refresh), '', { 'data-close-refresh': true })),
    h('p', {}, `수거일 ${peer.work_date} · ${peer.hq ? '본청' : peer.scope}`),
    !peer.hq && peer.has_transfers ? h('p', { class: 'notice' },
      '마감을 기록하면 이관받은 접수의 현재 숫자를 확인한 것으로 남습니다. 일정·배정·수납 정정은 원본 PC에 요청하세요.') : null,
    blocked ? h('div', { class: 'notice warn' }, h('strong', {}, '본청 마감 확정 보류'),
      h('ul', {}, ...held.map((s) => h('li', {}, `${s.label} · ${s.reason}`)),
        peer.duplicates ? h('li', {}, `같은 접수가 여러 원본에 ${peer.duplicates}건 있습니다. 원본 PC에서 중복 접수를 정리하세요.`) : null), reasonHint) : null,
    peer.hq && peer.unchecked.length ? h('div', { class: 'notice warn', 'data-close-unchecked': true }, h('strong', {}, '연결되지 않아 확인하지 못한 PC'),
      uncheckedList(peer.unchecked),
      h('p', {}, '먼저 그 PC를 켜고 동기화하세요. 켤 수 없으면 담당자가 사유를 적고 마감을 기록합니다. 그 회차는 "동 자료 미확인"으로 남고, PC가 다시 연결되면 처리할 일의 "다시 마감할 날"에 나옵니다.'),
      reasonField) : null,
    peer.returned.length ? h('p', { class: 'notice warn' },
      `${reviewing ? '팀장 확인 보류 · ' : ''}동 자료 미확인으로 마감한 뒤 다시 연결된 PC가 있습니다 (${peer.returned.join(', ')}). 담당자가 마감을 다시 기록하세요.`) : null,
    reviewing && peer.changed.length ? h('p', { class: 'notice warn' },
      `팀장 확인 보류 · 마감 기록 후 ${peer.changed.join(', ')} 자료가 바뀌었습니다. 담당자가 마감을 다시 기록하세요.`) : null,
    h('div', { class: 'tablewrap' }, h('table', { class: 'grid' }, h('thead', {}, h('tr', {},
      ...['원본 PC · 허용 동', '마감·연결 상태', '불러온 수거일 · 최근 확인', '건수·금액'].map((t) => h('th', { scope: 'col' }, t)))),
      h('tbody', {}, h('tr', {}, h('th', { scope: 'row' }, '이 PC'), h('td', {}, '현재 자료'), h('td', {}, peer.work_date), h('td', {}, figures(peer.own))),
        ...rows),
      h('tfoot', {}, h('tr', {}, h('th', { scope: 'row', colspan: 3 }, peer.pending.length ? '현재 확인분 합계' : '합계'),
        h('td', {}, peer.combined ? figures(peer.combined) : '원본 중복 확인 후 합산'))))),
    peer.hq && peer.by_dong && Object.keys(peer.by_dong).length ? h('div', { class: 'tablewrap' },
      h('table', { class: 'grid', 'aria-label': '담당 동별 합계' },
        h('thead', {}, h('tr', {}, h('th', { scope: 'col' }, '현재 담당 동'), h('th', { scope: 'col' }, '동별 건수·금액'))),
        h('tbody', {}, ...Object.entries(peer.by_dong).sort(([a], [b]) => a.localeCompare(b, 'ko')).map(([name, f]) =>
          h('tr', {}, h('th', { scope: 'row' }, name || '동 미지정'), h('td', {}, figures(f))))))) : null,
    h('p', { class: 'muted small' }, '접수 건수는 해당 수거일의 완료·미처리 건수입니다. 이월과 취소는 따로 표시합니다.'));
}

function carryOverview(candidates, outstanding) {
  const total = candidates.length;
  const panel = h('section', { class: 'card' }, h('h2', {}, `마감 이월 대상 ${total}건`));
  if (!total) {
    panel.append(h('p', { class: 'empty' }, '이월할 접수가 없습니다.'));
    return { panel, breakdown: '' };
  }
  const waiting = new Set(outstanding.map((x) => x.id));
  const counts = new Map();
  const entries = candidates.map((x) => {
    const reason = ['ASSIGNED', 'IN_PROGRESS'].includes(x.status) && waiting.has(x.id) ? '결과 미회수' : x.kind;
    counts.set(reason, (counts.get(reason) || 0) + 1);
    const row = h('tr', {}, h('td', {}, h('a', { href: `#/request/${x.id}` }, `${x.receipt_no} ${x.name}`)),
      h('td', {}, x.dong || '-'), h('td', {}, statusChip(x.status)), h('td', {}, reason), h('td', { class: 'code' }, x.to));
    return { reason, row };
  });
  const choices = h('div', { class: 'quick', role: 'group', 'aria-label': '이월 사유별 조회' });
  const tbody = h('tbody', {}, ...entries.map((entry) => entry.row));
  const breakdown = [...counts].map(([reason, n]) => `${reason} ${n}건`).join(' · ');
  for (const [reason, n] of [['', total], ...counts]) {
    const choice = btn(`${reason || '전체'} ${n}건`, () => {
      tbody.replaceChildren(...entries.filter((entry) => !reason || entry.reason === reason).map((entry) => entry.row));
      for (const button of choices.children) {
        button.classList.toggle('on', button === choice);
        button.setAttribute('aria-pressed', String(button === choice));
      }
    }, reason ? 'qchip' : 'qchip on', { 'aria-pressed': String(!reason) });
    choices.append(choice);
  }
  panel.append(h('p', {}, `마감을 기록하면 미처리 ${total}건의 예정일이 다음 업무일로 옮겨집니다.`), choices,
    sortable(h('table', {}, h('thead', {}, h('tr', {}, ...['접수', '동', '상태', '이월 사유', '옮길 날'].map((t) => h('th', { scope: 'col' }, t)))), tbody),
      { key: 'close-carry', cols: ['text', 'text', 'text', 'text', 'date'] }),
    h('p', { class: 'muted small' }, '옮길 날은 휴무일과 동별 수거 요일을 반영합니다. 마감하면 기존 배정이 풀리고 접수 이력에 이월 날짜가 남습니다.'));
  return { panel, breakdown };
}

// 마감 회차가 다음 업무일로 옮긴 접수. 마감하면 위 '이월 대상'은 비므로, 팀장은 여기서 보고 확인한다.
function carriedRound(c, open) {
  return h('details', { class: 'card', open: open || null }, h('summary', {}, `${c.seq}회차에서 이월한 접수 ${c.carried}건`),
    sortable(h('table', {}, h('thead', {}, h('tr', {}, ...['접수', '동', '이월 사유', '옮긴 날'].map((t) => h('th', { scope: 'col' }, t)))),
      h('tbody', {}, ...c.carried_items.map((x) => h('tr', {}, h('td', {}, h('a', { href: `#/request/${x.id}` }, `${x.receipt_no} ${x.name || ''}`)),
        h('td', {}, x.dong || '-'), h('td', {}, x.kind || '-'), h('td', { class: 'code' }, x.to))))), { key: `close-carried-${c.seq}`, cols: ['text', 'text', 'text', 'date'] }));
}

const CLOSE_HINT = '미처리 건이 있어도 마감할 수 있습니다. 위 이월 대상은 마감 기록 때 다음 업무일로 옮겨집니다. 마감한 날의 접수·수납을 고치거나 하차를 넣으면 "마감 후 수정"으로 남습니다.';
async function screenClose() {
  const s = (screenClose.s ||= { date: boot.today });
  const date = h('input', { type: 'date', value: s.date });
  const body = h('div', { onclick: () => { closeSeen[date.value] = Date.now(); }, oninput: () => { closeSeen[date.value] = Date.now(); } });
  let lastWant = null, seq = 0;
  const load = wrap(async (force) => {
    const want = date.value;
    if (!want) { seq++; lastWant = null; body.replaceChildren(h('p', { class: 'empty' }, '날짜를 골라 주세요.')); return; }
    if (!closeT0[want] || Date.now() - (closeSeen[want] || 0) > IDLE_RESET_MS) closeT0[want] = Date.now();
    closeSeen[want] = Date.now();
    if (force !== true && want === lastWant) return;  // 같은 날짜로 두 번 불러와 입력 중인 칸을 덮지 않게
    if (want !== lastWant) body.replaceChildren();
    lastWant = want; const my = ++seq;
    s.date = want;
    const d = await api('close?date=' + s.date);
    if (my !== seq) return;
    const note = h('input', { placeholder: '마감 메모', style: 'flex:1' });
    const role = boot.me.role;
    const last = d.closed;
    const approvalRequired = (d.close_approval_required ?? boot.settings.close_approval_required) !== false;
    const awaitsReview = (c) => approvalRequired && c.approval_required !== false && c.status === 'RECORDED';
    const peerSlot = h('div');
    const reason = h('input', { maxlength: 200, class: 'fill', placeholder: '예: 동 PC 고장, 수리 접수함 (이름·연락처·주소는 적지 마세요)' });
    const reasonField = ['ADMIN', 'INTAKE'].includes(role) ? h('label', { class: 'f' }, '동 자료를 확인하지 못하고 마감하는 사유 (필수)', reason) : null;
    let peerNow = d.peer;
    const updatePeer = (peer, archive) => {
      peerNow = peer;
      const held = (blocked) => [d.labels_pending && `배출표 ${d.labels_pending}장 미확정`, peer?.hq && (peer.blockers.some(blocked) || peer.duplicates) && '본청 마감 확정 보류'].filter(Boolean);
      const reasons = held((b) => !b.by.length);
      const record = body.querySelector('[data-close-record]');
      const approve = body.querySelector('[data-close-approve]');
      const unread = held((b) => !b.accepted).length > 0;  // 담당자가 사유를 적지 않은, 연결되지 않는 PC
      if (record) record.disabled = reasons.length > 0;
      if (approve) approve.disabled = unread || Boolean(peer?.changed.length || peer?.returned.length);
      const hint = body.querySelector('[data-close-hint]');
      if (hint) hint.textContent = reasons.length ? `지금은 마감할 수 없습니다 · ${reasons.join(' · ')}. 위 안내를 먼저 처리하세요.`
        : approve?.disabled ? `지금은 팀장 확인을 할 수 없습니다. ${unread ? '연결되지 않는 PC를 켜고 동기화하거나, 담당자가 사유를 적고 마감을 다시 기록해야 합니다.' : '위 안내를 먼저 처리하세요.'}` : CLOSE_HINT;
      peerSlot.replaceChildren();
      if (peer) {
        peerSlot.append(sharedClosePanel(peer, async () => {
          const latest = await api('close?date=' + want);
          if (my !== seq) return;
          const returnFocus = document.activeElement === document.body;
          updatePeer(latest.peer, latest.receipt_archive);
          if (returnFocus) (peerSlot.querySelector('[data-close-refresh], .close-receipts[tabindex]') || date).focus({ preventScroll: true });
        }, last && awaitsReview(last), reasonField));
      }
      const receipts = peer || archive ? closeReceiptPanel(peer || archive, !peer, last) : null;
      if (receipts) peerSlot.append(receipts);
    };
    const roundStatus = (c, summary = false) => {
      if (c.status === 'APPROVED') return summary ? chip(`팀장 확인 (${c.approved_by})`, 'ok') : `${c.approved_by} · ${kst(c.approved_at)}${c.approve_note ? ' · ' + c.approve_note : ''}`;
      if (c.approval_required === false) return chip('단독 마감 완료', 'ok');
      if (awaitsReview(c)) return chip(summary ? '팀장 확인 전' : '확인 전', 'warn');
      return chip('담당자 기록', 'neutral');
    };
    // 단독 마감은 기록 직후 자동 백업한다. 마감은 저장됐는데 백업만 실패한 경우를 '단독 마감 완료' 한 줄로 덮지 않고
    // 같은 회차에 실패 사유·백업 설정·다시 시도를 함께 보여 준다(다시 시도는 백업만 하고 마감·이월은 새로 만들지 않는다).
    // 마감 뒤 보유기간 지난 개인정보 정리가 실패한 회차: 마감은 남았지만 정리는 다시 해야 한다(조용히 넘기지 않음)
    const purgeNotice = (c) => (c && c.pii_purge_error ? h('div', { class: 'notice bad', role: 'alert', 'data-close-purge': 'failed' },
      h('strong', {}, `${c.seq}회차 `), c.pii_purge_error, ' ',
      role === 'ADMIN' ? h('a', { href: '#/settings/privacy' }, '개인정보 설정 열기 →') : null) : null);
    const backupNotice = (c) => {
      if (!c || c.approval_required !== false || !c.backup) return null;
      if (c.backup.ok) return h('p', { class: 'small muted', 'data-close-backup': 'ok' }, `${c.seq}회차 자동 백업 완료${c.backup.file ? ' · ' + c.backup.file : ''}`);
      return h('div', { class: 'notice bad', role: 'alert', 'data-close-backup': 'failed' },
        h('strong', {}, `${c.seq}회차 마감은 기록되었습니다. 자동 백업은 완료되지 않았습니다. `), c.backup.error || '실패 사유를 확인하지 못했습니다.',
        h('div', { class: 'row' },
          role === 'ADMIN' ? h('a', { href: '#/settings/backup' }, '백업 설정 열기 →') : h('span', { class: 'small' }, '백업 키·보관 위치는 운영 관리자가 설정 → 백업에서 확인합니다.'),
          ['ADMIN', 'INTAKE'].includes(role) ? btn('백업 다시 시도', wrap(async () => {
            const res = await post('close/backup', { date: s.date });
            toast(res.backup && res.backup.ok ? `${res.seq}회차 자동 백업을 완료했습니다` : `자동 백업이 다시 실패했습니다: ${(res.backup && res.backup.error) || ''}`, !(res.backup && res.backup.ok));
            load(true); refreshBadges(true);
          }), 'small') : null),
        h('p', { class: 'small' }, '다시 시도해도 마감 회차와 이월은 새로 만들어지지 않습니다.'));
    };
    const teams = d.result_recovery || [];
    const missing = d.crews_no_result || [];
    const teamMissing = (c) => c.missing == null ? c.crew : `${c.crew} · 갱신본 ${c.assign_ver} · 미회수 ${c.missing}건`;
    const carry = carryOverview(d.carry, d.no_result);
    const checks = [
      ['결과 미회수 (배정했으나 결과 없음)', d.no_result, (x) => `${x.receipt_no} ${x.name}`],
      ['재방문 후보 (일부·미수거·보류)', d.revisit, (x) => `${x.receipt_no} ${x.name} · ${STATUS[x.status]} · 남은 ${x.remaining}${x.next_date ? ` · 재방문 약속 ${x.next_date}${x.appt ? ' ' + x.appt[0] + (x.appt[1] ? '~' + x.appt[1] : '') : ''}` : ''}`],
      ['금액 확인 대기', d.pending_fee, (x) => `${x.receipt_no} ${x.name} · ${x.count}건`],
      ['수납 확인 필요 (미납·부족·과납·금액 미확정)', d.payments, (x) => `${x.receipt_no} ${x.name} · ${PAY[x.status]} · 부과 ${x.levied == null ? '미확정' : won(x.levied)} / 납부 ${won(x.paid)}`],
      ['취소된 접수의 수거 기록', d.cancelled_collected || [], (x) => `${x.receipt_no} ${x.name} · 수거 ${x.qty}개 · 수거분 금액 ${x.amount == null ? '미확정' : won(x.amount)} / 납부 ${won(x.paid)}`],
      ['스티커·신고필증 없음·번호 불일치', d.sticker_issues || [], (x) => `${x.receipt_no} ${x.name} · ${x.kinds.join('·')} ${x.count}건${x.left ? ` · 미수거 ${x.left}` : ''}`],
      ['추가 금액 고지 거부', d.fee_refused || [], (x) => `${x.receipt_no} ${x.name} · 추가 ${won(x.extra || 0)} 거부 (해당 품목 미수거)`],
      ['미수거 부재 증거 없음 (사진·사유 없음)', d.no_evidence || [], (x) => `${x.receipt_no} ${x.name}`],
    ];
    const outside = d.outside_scope || [];
    const outsideText = `담당 동이 아니거나 동을 정하지 못한 이 PC의 원본 ${outside.length}건은 이 마감에 들어가지 않습니다.`;
    const emptyChecks = checks.filter(([, rows]) => !rows.length);
    const activeChecks = checks.filter(([, rows]) => rows.length);
    body.replaceChildren(...[
      h('div', { class: 'card' }, h('h2', {}, `${s.date} 접수 ${d.total}건`), h('div', { class: 'row' }, ...Object.entries(d.by_status).map(([k, v]) => { const el = statusChip(k); el.textContent = `${STATUS[k] || k} ${v}`; return el; })),
        h('p', {}, `충돌 미처리 ${d.conflicts}건 · 사진 미회수 ${d.photos_missing}장 · 수신 미확인 전송 ${d.unconfirmed_bundles}건`),
        d.labels_pending ? h('section', { class: 'notice warn', 'aria-label': '배출표 마감 보류' },
          h('strong', {}, `마감 보류 · 수거 ${d.label_holds.length}건의 배출표 ${d.labels_pending}장 미확정`),
          h('p', {}, '수거 기록과 사진은 보관됩니다. 실제 수거일의 실물 확인과 행정동 재고를 대조하세요. ',
            canOpen('labels') ? h('a', { href: '#/labels' }, '배출표 관리 열기') : null),
          h('ul', {}, ...d.label_holds.map((x) => h('li', {},
            canOpen('requests') ? h('a', { href: '#/request/' + encodeURIComponent(x.id) + (x.dong ? '' : '?focus=dong') }, x.receipt_no) : x.receipt_no,
            ` · ${x.dong || '동 미지정'} · 미배정 ${x.pending}장${x.unchecked ? ' (실물 확인 대기 ' + x.unchecked + '장)' : ''}`)))) : null,
        missing.length ? h('div', { class: 'notice bad' }, h('strong', {}, '결과 미회수 팀 '), missing.map(teamMissing).join(', '),
          afterWork(s.date) ? ' — 수거팀에 [결과 보내기]를 요청하세요. ' : ` — 근무 끝(${workEnd()}) 전이면 아직 수거 중일 수 있습니다. `, canOpen('results') ? h('a', { href: '#/results' }, '결과 가져오기 →') : null) : null,
        d.working ? h('p', { class: 'notice warn small' }, `${s.date}은(는) 수거일이 아닙니다 · ${d.working}`) : null,
        last ? h('p', {}, last.approval_required === false ? null : chip('마감 기록됨', 'ok'), roundStatus(last, true),
          ` ${last.seq}회차 · ${kst(last.closed_at)} · ${last.closed_by || '-'} ${last.note || ''}`) : null,
        last?.unchecked ? h('p', { class: 'notice warn' }, `${last.seq}회차 · ${uncheckedText(last.unchecked)}`) : null,
        backupNotice(last), purgeNotice(last)),
      d.peer || d.receipt_archive ? peerSlot : null,
      h('section', { class: 'card', 'aria-label': '팀별 결과 회수' }, h('h2', {}, '팀별 결과 회수'),
        teams.length ? h('div', { class: 'tablewrap' }, h('table', { class: 'grid' },
          h('thead', {}, h('tr', {}, ...['수거팀', '목록 수신·현장 결과', '접수 건수·반영 시각'].map((label) => h('th', { scope: 'col' }, label)))),
          h('tbody', {}, ...teams.map((r) => h('tr', {}, h('th', { scope: 'row' }, r.crew, h('div', { class: 'muted small' }, `갱신본 ${r.assign_ver}`)),
            h('td', {}, h('div', { class: 'row' }, ...recoveryTags(r))), h('td', {}, recoveryCounts(r)))))))
          : h('p', { class: 'empty' }, chip('배정 전', 'neutral'), ' 확정된 배정이 없습니다.'),
        teams.length ? h('p', { class: 'muted small' }, '현장 반영은 해당 날짜·팀·갱신본에서 확인된 최종 방문 결과를 셉니다. 목록을 다시 보내기 전에 받은 갱신본으로 끝낸 곳은 따로 표시합니다.') : null),
      carry.panel,
      outside.length ? h('div', { class: 'card' }, h('h2', {}, `이 마감에 들어가지 않는 접수 ${outside.length}건`),
        h('p', { class: 'notice warn small' }, outsideText, ' 이 접수를 공유받은 담당 동 PC나 [전체 동]을 공유받은 본청이 확인합니다. 동이 틀렸거나 비어 있으면 접수에서 고치세요.'),
        h('ul', { class: 'linklist' }, ...outside.map((x) => h('li', {}, h('a', { href: `#/request/${x.id}${x.dong ? '' : '?focus=dong'}` },
          `${x.receipt_no} · ${x.dong || '동 미지정'} · ${STATUS[x.status] || x.status}`))))) : null,
      activeChecks.length ? h('div', { class: 'grid2' }, ...activeChecks.map(([title, rows, fmt]) =>
        h('div', { class: 'card' }, h('h2', {}, `${title} ${rows.length}건`),
          h('ul', { class: 'linklist' }, ...rows.map((x) => h('li', {}, x.id ? h('a', { href: `#/request/${x.id}` }, fmt(x)) : fmt(x))))))) : null,
      emptyChecks.length ? h('details', { class: 'card' }, h('summary', {}, `해당 사항 없는 점검 ${emptyChecks.length}개`),
        h('ul', {}, ...emptyChecks.map(([title]) => h('li', {}, `${title} 0건`)))) : null,
      d.post_close_edits.length ? h('div', { class: 'card' }, h('h2', {}, `마감 후 수정 ${d.post_close_edits.length}건`),
        sortable(h('table', {}, h('thead', {}, h('tr', {}, ...['시각', '작업자', '대상', '작업', '사유'].map((t) => h('th', {}, t)))),
          h('tbody', {}, ...d.post_close_edits.map((x) => h('tr', {}, cell(kst(x.at), x.at, 'nowrap'), h('td', {}, x.actor || ''), h('td', {}, x.request_id ? h('a', { href: `#/request/${x.request_id}` }, x.receipt_no || '접수') : ''),
            h('td', {}, `${ENTITY[x.entity] || x.entity} ${ACTION[x.action] || x.action}`), h('td', {}, x.reason))))), { key: 'close-edits', cols: ['date', 'text', 'text', 'text', 'text'] })) : null,
      unloadCard(d),
      d.closes.length ? h('div', { class: 'card' }, h('h2', {}, '마감 기록 회차'), sortable(h('table', {}, h('thead', {}, h('tr', {}, ...['회차', '기록', '기록자', '이월', '메모', '마감 상태'].map((t) => h('th', {}, t)))),
        h('tbody', {}, ...d.closes.map((c) => h('tr', {}, h('td', {}, `${c.seq}회차`), cell(kst(c.closed_at), c.closed_at, 'nowrap'), h('td', {}, c.closed_by || '-'), h('td', {}, `${c.carried}건`), h('td', {}, c.note || ''),
          h('td', {}, roundStatus(c), c.approval_required === false && c.backup && !c.backup.ok ? chip('백업 실패', 'bad') : null,
            c.unchecked ? h('div', { class: 'small' }, uncheckedText(c.unchecked)) : null))))), { key: 'close-log', cols: ['num', 'date', 'text', 'num', 'text', null] })) : null,
      ...d.closes.filter((c) => c.carried_items?.length).reverse().map((c) => carriedRound(c, c.seq === last.seq)),
      h('div', { class: 'card row' }, ['ADMIN', 'INTAKE'].includes(role) ? [note, btn(last ? '마감 다시 기록' : '마감 기록', wrap(async () => {
        const skipped = peerNow?.hq ? peerNow.unchecked : [];
        const why = reason.value.trim();
        if (skipped.length && !why) { toast('동 자료를 확인하지 못하고 마감하는 사유를 적으세요.', true); reason.focus(); return; }
        const skipBox = skipped.length ? h('div', { class: 'notice warn' }, h('strong', {}, `동 자료 미확인으로 마감 · 사유: ${why}`), uncheckedList(skipped)) : null;
        const warnBox = missing.length ? h('div', { class: 'notice bad close-warn' }, h('strong', {}, `결과 미회수 팀 ${missing.length}곳`),
          h('ul', {}, ...missing.map((c) => h('li', {}, teamMissing(c)))),
          h('p', { class: 'small' }, '수거팀에 결과를 요청하거나 마감을 계속 기록할 수 있습니다. 이월은 위 마감 이월 대상에 적용됩니다.')) : null;
        if (!(await confirmDlg(last ? '마감 다시 기록' : '마감 기록', `${s.date} 마감을 기록합니다.` + (d.carry.length ? ` 미처리 ${d.carry.length}건(${carry.breakdown})의 예정일이 다음 업무일로 옮겨집니다.` : '') + (approvalRequired ? ' 기록은 회차로 쌓이며 팀장 확인을 받아야 합니다.' : ' 기록하면 이번 회차의 단독 마감이 완료됩니다.'),
          { ok: skipped.length ? '동 자료 미확인으로 마감' : missing.length ? '그래도 마감 기록' : '마감 기록', more: [skipBox, warnBox, outside.length ? h('p', { class: 'notice warn' }, outsideText) : null].filter(Boolean) }))) return;
        const r = await postOnce(`close:${s.date}`, 'close', { date: s.date, note: note.value, ...(skipped.length ? { unchecked_reason: why, unchecked_nodes: skipped.map((u) => u.node) } : {}), close_secs: closeT0[s.date] ? Math.round((Date.now() - closeT0[s.date]) / 1000) : null }); delete closeT0[s.date];
        const backupFailed = r.approval_required === false && r.backup && !r.backup.ok;
        toast(`${r.approval_required === false ? (backupFailed ? '단독 마감을 기록했습니다' : '단독 마감을 완료했습니다') : '마감을 기록했습니다'} (${r.seq}회차${r.carried.length ? ` · 이월 ${r.carried.length}건` : ''})`);
        if (backupFailed) toast(`자동 백업은 완료되지 않았습니다: ${r.backup.error || '사유 확인 필요'}`, true);
        if (r.pii_purge_error) toast(r.pii_purge_error, true);
        (r.warnings || []).forEach((w) => toast(w, true)); load(true); refreshBadges(true);
      }), 'primary', { 'data-close-record': true })] : null,
        ['ADMIN', 'LEAD'].includes(role) && last && awaitsReview(last) ? btn('팀장 확인', wrap(async () => {
          const why = await modal({ title: `${s.date} 마감 확인 (${last.seq}회차)`, ok: '확인 기록', body: [last.unchecked ? h('p', { class: 'notice warn' }, uncheckedText(last.unchecked)) : null, h('p', {}, '담당자가 기록한 마감 내용(이월·수납 확인·마감 후 수정)을 검토했으면 확인을 기록합니다. 기록한 사람은 확인할 수 없습니다.'), h('label', { class: 'f' }, '메모', h('input', { id: 'approve-note', class: 'fill' }))],
            onOk: () => post('close/approve', { date: s.date, note: document.getElementById('approve-note').value }) });
          if (why) {
            toast('마감을 확인했습니다');
            if (why.backup) toast(why.backup.ok ? '자동 백업을 완료했습니다' : `자동 백업은 완료되지 않았습니다: ${why.backup.error || '사유 확인 필요'}`, !why.backup.ok);
            if (why.pii_purge_error) toast(why.pii_purge_error, true);
            load(true);
          }
        }), 'primary', { 'data-close-approve': true }) : null,
        h('span', { class: 'muted', 'data-close-hint': true }, CLOSE_HINT))].filter(Boolean));
    updatePeer(d.peer, d.receipt_archive);
  });
  date.addEventListener('change', load); load();
  return h('div', {}, h('div', { class: 'pagehead' }, h('h1', {}, '일일 마감'), h('label', { class: 'f inline' }, '수거일', date)), body);
}

// 행정동 관리: 기본 목록 자동 등록 뒤 이름·사용·기본 담당 팀·수거 요일·일일 한도·주소 판별 낱말 설정

export {
  closeSeen, closeT0, screenClose,
};
