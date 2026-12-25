// PC 화면: 내 계정·사용자·변경 이력·진단
import { BUILTIN_FEES } from '/web/fees-data.js';
import { ACTION, ENTITY, RECON, REFUND_CAUSE, STATUS, api, boot, btn, cell, chip, confirmDlg, download, go, grid, h, kst, mb, pagehead, post, prefsControls, render, setBoot, sortable, toast, wrap } from '../core.js';
import { purgeLogTable } from '../widgets.js';

function screenMe() {
  const me = boot.me;
  const old = h('input', { type: 'password', autocomplete: 'current-password' }), pw = h('input', { type: 'password', autocomplete: 'new-password' }), pw2 = h('input', { type: 'password', autocomplete: 'new-password' });
  const msg = h('p', { class: 'msg' });
  return h('div', {}, h('h1', {}, '내 계정'),
    me.must_change ? h('div', { class: 'card notice warn' }, '관리자가 정한 임시 비밀번호입니다. 업무를 시작하기 전에 새 비밀번호로 바꿔 주세요.') : null,
    h('div', { class: 'card', style: 'max-width:460px' }, h('dl', { class: 'kv' }, h('dt', {}, '아이디'), h('dd', {}, me.username), h('dt', {}, '이름'), h('dd', {}, me.display_name), h('dt', {}, '역할'), h('dd', {}, me.role_label)),
      h('label', { class: 'f' }, '현재 비밀번호', old), h('label', { class: 'f' }, '새 비밀번호 (10자 이상)', pw), h('label', { class: 'f' }, '새 비밀번호 확인', pw2),
      h('p', { class: 'muted small' }, '아이디가 들어간 비밀번호와 같은 글자를 되풀이한 비밀번호는 쓸 수 없습니다.'),
      btn('비밀번호 바꾸기', wrap(async () => {
        if (pw.value !== pw2.value) throw new Error('두 번 입력한 비밀번호가 다릅니다.');
        await post('password', { old: old.value, password: pw.value }); toast('바꿨습니다'); const next = me.role === 'DONG' ? '#/dongs' : '#/requests'; setBoot(null); go(next); render();
      }, msg), 'primary'), msg),
    h('div', { class: 'card', style: 'max-width:460px' }, h('h2', {}, '화면 설정'), h('p', { class: 'muted small' }, '테마와 글자 크기는 계정마다 저장되어 다른 PC에서 로그인해도 같게 보입니다. 지도와 인쇄물은 항상 밝게 표시합니다.'), prefsControls()));
}

// ------------------------------------------------------------ 사용자·변경 이력 (운영 관리자)
const ROLE = { ADMIN: '운영 관리자', INTAKE: '접수 담당자', DONG: '동 담당자(지정 동)', FIELD: '수거팀', LEAD: '팀장(검토자)' };
const KEY = { crew: '팀', date: '날짜', ver: '갱신본', n: '건수', count: '건수', reason: '사유', role: '역할', username: '아이디', status: '상태', source: '출처', adjusted: '조정',
  rev_no: '개정', effective_from: '시행일', rows: '행', price: '단가', fee_rate_id: '품목', confirmed_by: '확인자', file: '파일', bytes: '크기', start: '시작', end: '끝', amount: '금액',
  kind: '구분', method: '방법', applied: '반영', conflict: '충돌', skipped_duplicate: '중복', stops: '지점', open_items: '미처리', retention_days: '보관 일수', line: '품목 행',
  from: '이전', to: '이후', code: '사유 코드', seq: '회차', carried: '이월', unchecked: '동 자료 미확인', after_close: '마감 후 수정', dong: '동', channel: '경로', pii: '개인정보 포함', refund_needed: '환불 필요', request: '접수', rate: '감면율', proof: '증빙 확인', checker: '확인자', ref: '영수번호', ok: '정상', trigger: '실행',
  cutoff: '기준일', years: '보유기간(년)', matched: '일치', cause: '사유', fpr: '키 지문', basis: '기준', unit: '단위', deleted: '삭제', dest2_ok: '두 번째 위치', error: '오류', receipt_skip: '접수번호 건너뜀', levy_skip: '부과번호 건너뜀', list_skip: '목록 갱신본 건너뜀',
  crew_id: '팀', device_id: '연결 휴대폰', weekdays: '수거 요일', limit: '하루 한도(건)', limit_m3: '하루 한도(m³)', reset_by_admin: '관리자가 재설정', active: '사용', keywords: '주소 낱말', label: '이름', depot: '차고지',
  dong_id: '동', dong_ids: '담당 동', from_dong_ids: '이전 담당 동', stock_dong_id: '재고 동', scope: '담당 범위', other: '상대 지점', via: '소개한 지점', keep_peer: '남긴 지점', action: '작업', actor: '작업자', entity: '대상',
  work_date: '수거일', collected_on: '수거일', date_from: '시작', date_to: '끝', from_ver: '이전 버전', req_ver: '접수 버전', fields: '고친 칸', receipt_no: '접수번호', temp_no: '휴대폰 임시번호', origin: '접수한 곳', device: '휴대폰', released: '배정 풀림', was: '이전 상태',
  approval_required: '팀장 확인 필요', close_secs: '마감에 걸린 시간(초)', intake_secs: '접수에 걸린 시간(초)', failed: '실패', by: '묶은 기준', edit: '고친 방법', matrix_source: '거리 계산', reviewed: '검토 확인', batch: '배정', batch_id: '배정', frames: 'QR 장수', entry_until: '입력 기한',
  field_intakes: '현장 접수', labels_assigned: '배출표 배정', labels_pending: '배출표 대기', labels_voided: '배출표 무효', photos_expected: '받을 사진', review: '검토 필요', proofs: '확인 기록', number: '번호', automatic: '자동', already: '이미 받음', hash_mismatch: '내용 불일치', recovered: '회수', unexpected: '목록에 없음',
  account_checked: '계좌 확인', round_unit: '끝수 단위', confirmed: '확인', payment: '수납', import: '가져오기', created: '등록', skipped: '건너뜀', invalid: '오류', region: '지역', days: '일수', files: '파일', replaced: '이전 키',
  key: '항목', keys: '항목', base_keys: '기존 방식 수치', calls: '요청 수', estimated: '추정한 구간', access_rows: '접속기록 행', audit_rows: '변경 이력 행', incremental: '새 기록만', minute: '시각', before: '이전', after: '이후', renamed_from: '바꾸기 전 이름', record_id: '기록 번호', request_id: '접수', outcome: '결과', from_at: '이전 시각', to_at: '이후 시각',
  notes: '메모', close_logs: '마감 기록', repaired_requests: '고친 접수', repaired_close_logs: '고친 마감 기록',
  protected: '개인정보 보호 인쇄', route_positions: '방문 위치 표시', m3: '부피(m³)', kg: '무게(kg)', keep: '남긴 개수', lost: '이 PC에만 남은 접수', reduction: '감면 사유', assignee: '담당자', due_date: '처리 기한', added: '이번 수거', total: '누적 수거', labels_remaining: '남은 배출표', closed_dates: '마감한 날',
  seq_reused: '순번 겹침', purged: '파기 자료 제외', stored_other: '기타 기록', ignored: '반영하지 않은 기록', unloads: '하차', requests: '접수', events: '기록', photos_recovered: '사진', unloads_applied: '하차', renamed: '바꾼 접수번호', lines_renumbered: '번호를 바꾼 품목 행' };
const FIELD = { name: '이름', phone: '연락처', address: '주소', spot_note: '상세 위치', memo: '메모', planned_date: '예정일', items: '품목' };  // 이력의 '고친 칸'(값은 남지 않음)
async function screenUsers() {
  const msg = h('p', { class: 'msg' });
  const users = await api('users');
  const F = { username: h('input', { placeholder: '아이디 (영문)' }), display_name: h('input', { placeholder: '이름' }),
    role: h('select', { 'aria-label': '새 계정 역할' }, ...Object.entries(ROLE).map(([k, t]) => h('option', { value: k, selected: k === 'INTAKE' }, t))),
    crew: h('select', { hidden: true }, h('option', { value: '' }, '(팀 선택)'), ...boot.crews.map((c) => h('option', { value: c.id }, c.name))), password: h('input', { type: 'password', placeholder: '임시 비밀번호 (10자 이상)', autocomplete: 'new-password' }) };
  const dongs = boot.dongs || [];
  const dongChoices = (selected = [], prefix = '새 계정') => dongs.map((d) => h('label', { class: 'row' }, h('input', { type: 'checkbox', value: d.id, checked: selected.includes(d.id), disabled: !d.active && !selected.includes(d.id), 'aria-label': `${prefix} 담당 동 ${d.name}` }), `${d.name}${d.active ? '' : ' (중지)'}`));
  const newDongs = h('fieldset', { class: 'dong-workspace dw-user-dongs', hidden: true }, h('legend', {}, '담당 동 (여러 개 선택 가능)'), ...dongChoices());
  F.role.addEventListener('change', () => { F.crew.hidden = F.role.value !== 'FIELD'; newDongs.hidden = F.role.value !== 'DONG'; });
  const dongSel = (u) => {
    const checks = h('div', { class: 'dw-dong-checks' }, ...dongChoices(u.dong_ids || [], u.username));
    const note = h('p', { class: 'msg', role: 'status' });
    const label = () => (u.dong_ids || []).length ? `${(u.dong_ids || []).map((id) => dongs.find((d) => d.id === id)?.name || '미등록 동').join(', ')} · 지정 범위 수정` : '담당 동 없음 · 접근 불가';
    const summary = h('summary', {}, label());
    const save = btn('담당 동 저장', async () => {
      const ids = [...checks.querySelectorAll('input:checked')].map((x) => x.value);
      if (!ids.length && u.active) { note.textContent = '사용 중인 동 담당자는 담당 동을 하나 이상 선택하세요.'; return; }
      save.disabled = true; note.textContent = '';
      try { await post(`users/${u.id}/dongs`, { dong_ids: ids }); u.dong_ids = ids; summary.textContent = label(); note.textContent = '담당 동을 저장했습니다. 새 권한은 다음 요청부터 적용됩니다.'; }
      catch (e) { note.textContent = e.message; } finally { save.disabled = false; }
    }, 'small');
    return h('details', { class: 'dong-workspace dw-user-dongs' }, summary, checks, save, note);
  };
  const crewSel = (u) => {
    const sel = h('select', { class: 'small', 'aria-label': `${u.username} 수거팀` }, h('option', { value: '' }, '(팀 없음 — 아무것도 안 보임)'), ...boot.crews.map((c) => h('option', { value: c.id, selected: c.id === u.crew_id }, c.name)));
    sel.addEventListener('change', wrap(async () => { await post(`users/${u.id}/crew`, { crew_id: sel.value }); toast('팀을 연결했습니다'); }));
    return sel;
  };
  const utable = h('table', { class: 'grid' }, h('thead', {}, h('tr', {}, ...['아이디', '이름', '역할', '업무 범위 / 팀', '상태', '마지막 로그인', ''].map((t) => h('th', {}, t)))),
    h('tbody', {}, ...users.map((u) => h('tr', {}, h('td', {}, u.username), h('td', {}, u.display_name), h('td', {}, ROLE[u.role]),
      h('td', {}, u.role === 'FIELD' ? crewSel(u) : u.role === 'DONG' ? dongSel(u) : h('span', { class: 'muted' }, '전체 동')),
      h('td', {}, u.active ? (u.must_change ? chip('임시 비밀번호', 'warn') : chip('사용', 'ok')) : chip('중지', 'bad')),
      cell(u.last_login_at ? kst(u.last_login_at) : '—', u.last_login_at || ''),
      h('td', {}, btn(u.active ? '중지' : '다시 사용', wrap(async () => {
          if (u.active && !(await confirmDlg('사용자 중지', `${u.username}(${u.display_name}) 계정을 중지합니다. 지금 로그인한 화면도 바로 끊깁니다. 기록은 남고 [다시 사용]으로 되돌릴 수 있습니다.`, { ok: '중지', danger: true }))) return;
          await post(`users/${u.id}/active`, { active: !u.active }); render();
        }, msg), 'small'), ' ',
        (() => {
          // 임시 비밀번호는 화면에 그대로 보이지 않게 가린 입력칸으로 받는다
          const pw = h('input', { type: 'password', placeholder: '새 임시 비밀번호 (10자 이상)', autocomplete: 'new-password', 'aria-label': `${u.username} 새 임시 비밀번호`, hidden: true, class: 'w-m' });
          const ok = btn('저장', wrap(async () => { await post(`users/${u.id}/password`, { password: pw.value }); toast('재설정했습니다. 다음 로그인 때 바꾸게 됩니다.'); render(); }, msg), 'small primary', { hidden: true });
          return h('span', { class: 'row' }, btn('비밀번호 재설정', () => { pw.hidden = !pw.hidden; ok.hidden = pw.hidden; if (!pw.hidden) pw.focus(); }, 'small'), pw, ok);
        })())))));
  sortable(utable, { key: 'users', cols: ['text', 'text', 'text', null, 'text', 'date', null] });
  // 변경 이력: 기간·대상·작업자로 거르고 쪽 나눔, 거른 목록 CSV(개인정보 없음)
  const ents = { ...ENTITY, ...boot.audit_entities };
  const fEntity = h('select', { 'aria-label': '대상' }, h('option', { value: '' }, '전체 대상'), ...Object.entries(ents).map(([v, t]) => h('option', { value: v }, t)));
  const fFrom = h('input', { type: 'date', value: boot.today, 'aria-label': '기간 시작' }), fTo = h('input', { type: 'date', value: boot.today, 'aria-label': '기간 끝' });
  const fActor = h('select', { 'aria-label': '작업자' }, h('option', { value: '' }, '전체 작업자'), h('option', { value: 'system' }, 'system'), ...users.map((u) => h('option', { value: u.username }, u.username)));
  const tbody = h('tbody'), info = h('span', { class: 'muted small' }), pager = h('div', { class: 'pager' });
  let page = 1;
  const qs = () => new URLSearchParams({ entity: fEntity.value, date_from: fFrom.value, date_to: fTo.value, actor: fActor.value });
  const load = wrap(async () => {
    const res = await api(`audit?${qs()}&page=${page}&size=100`);
    page = res.page;
    info.textContent = `총 ${res.total.toLocaleString()}건`;
    tbody.replaceChildren(...(res.rows.length ? res.rows.map((a) => h('tr', {}, cell(kst(a.at), a.at, 'nowrap'), h('td', {}, a.actor || '—'), h('td', {}, ents[a.entity] || a.entity), h('td', {}, ACTION[a.action] || a.action,
      a.detail && a.detail.includes('"after_close"') ? chip('마감 후 수정', 'warn') : null),
      h('td', { class: 'mono' }, a.entity_id ? a.entity_id.slice(0, 8) : ''), h('td', { class: 'detail' }, summarizeDetail(a.detail, a.entity)))) : [h('tr', {}, h('td', { colspan: 6, class: 'muted' }, '기록이 없습니다.'))]));
    pager.replaceChildren(btn('‹ 이전', () => { page -= 1; load(); }, 'small', { disabled: page <= 1 }), h('span', { class: 'pg' }, `${res.page} / ${res.pages}쪽`), btn('다음 ›', () => { page += 1; load(); }, 'small', { disabled: page >= res.pages }));
  });
  [fEntity, fFrom, fTo, fActor].forEach((x) => x.addEventListener('change', () => { page = 1; load(); }));
  load();
  const admin = boot.me.role === 'ADMIN';
  const purge = await api('privacy').catch(() => null);
  return h('div', {}, pagehead(admin ? '사용자·변경 이력' : '변경 이력', h('a', { href: '#/access', class: 'small' }, '개인정보 접속기록 →')),
    admin ? h('div', { class: 'card' }, h('h2', {}, '사용자'), h('div', { class: 'tablewrap' }, utable),
      h('div', { class: 'row', style: 'margin-top:12px' }, F.username, F.display_name, F.role, F.crew, F.password,
        btn('사용자 추가', wrap(async () => { if (F.role.value === 'FIELD' && !F.crew.value) throw new Error('수거팀 계정은 팀을 골라 주세요.'); const dongIds = [...newDongs.querySelectorAll('input:checked')].map((x) => x.value); if (F.role.value === 'DONG' && !dongIds.length) throw new Error('동 담당자 계정은 담당 동을 하나 이상 선택하세요.'); await post('users', { username: F.username.value, display_name: F.display_name.value, role: F.role.value, password: F.password.value, crew_id: F.crew.value, ...(F.role.value === 'DONG' ? { dong_ids: dongIds } : {}) }); toast('추가했습니다. 첫 로그인 때 비밀번호를 바꾸게 됩니다.'); render(); }, msg), 'primary')), newDongs,
      h('p', { class: 'muted' }, '접수 담당자: 전체 동의 접수·배정·전송·결과·수납·마감 기록. 동 담당자: 지정한 동에서만 현황·접수·배정 업무. 팀장(검토자): 전체 동 조회·변경 이력·마감 확인(사용자·설정 관리와 업무 변경은 못 함). 수거팀: 연결한 팀에 배정된 접수만 조회, 그 팀 휴대폰의 결과·사진 가져오기, 그 팀 하차 기록. 운영 관리자: 전체와 설정·사용자·백업. 계정은 지우지 않고 중지합니다.'), msg) : null,
    h('div', { class: 'card' }, h('h2', {}, '변경 이력'), h('div', { class: 'row' }, '기간', fFrom, '~', fTo, fEntity, fActor, btn('새로 고침', load, 'small'), info, h('span', { class: 'grow' }),
      btn('CSV 내보내기', wrap(async () => { await download(`audit.csv?${qs()}`, `동구-변경이력-${fFrom.value || '처음'}_${fTo.value || '끝'}.csv`); toast('내려받았습니다 (내보낸 기록이 이력에 남습니다)'); }), 'small')),
      h('div', { class: 'tablewrap tall' }, sortable(h('table', { class: 'audit grid' }, h('thead', {}, h('tr', {}, ...['시각', '작업자', '대상', '작업', '번호', '내용'].map((t) => h('th', {}, t)))), tbody),
        { key: 'audit', cols: ['date', 'text', 'text', 'text', 'text', null], note: '이 쪽에 보이는 행 안에서만 정렬합니다' })), pager,
      h('p', { class: 'muted' }, '이력은 지우거나 고칠 수 없습니다. 새 기록은 해시 사슬로 이어져 고치거나 지우면 [접속기록 → 무결성 검사]에서 드러납니다. 내용에는 이름·연락처·주소를 넣지 않습니다(사유·건수·코드만). CSV도 같은 내용만 담습니다.')),
    admin ? diagCard() : null,
    purge ? h('div', { class: 'card' }, h('div', { class: 'panel-h' }, h('h2', {}, '개인정보 파기 대장'), h('span', { class: 'muted small' }, `보유기간 ${purge.retention_years}년 · 지금 대상 ${purge.preview.count}건`)),
      purgeLogTable(purge.log), admin ? h('a', { href: '#/settings/privacy', class: 'small' }, '보유기간·파기 설정 →') : null) : null);
}
function diagCard() {
  const body = h('div', {}, h('p', { class: 'muted' }, '불러오는 중…'));
  const load = wrap(async () => {
    const [d, o] = await Promise.all([api('diag'), api('ops-status')]);
    body.replaceChildren(
      h('dl', { class: 'kv compact' }, h('dt', {}, 'DB'), h('dd', {}, `${mb(d.db_bytes)} (WAL ${mb(d.wal_bytes)}, 빈 공간 ${mb(d.free_bytes)}) · 구조 ${d.schema_version} · auto_vacuum ${['NONE', 'FULL', 'INCREMENTAL'][d.auto_vacuum] || d.auto_vacuum}`),
        h('dt', {}, '사진'), h('dd', {}, `${(d.photos.count || 0).toLocaleString()}장 · ${mb(d.photos.bytes)}`),
        d.pre_migration ? [h('dt', {}, '업데이트 사본'), h('dd', {}, d.pre_migration.count ? `${d.pre_migration.count}개 · ${mb(d.pre_migration.bytes)} (state/pre-migration, 개인정보 포함 — 가장 새 1개 외에는 ${d.pre_migration.keep}개·${d.pre_migration.days}일 넘으면 자동 삭제)` : '없음')] : null,
        h('dt', {}, '서버'), h('dd', {}, `로그인 세션 ${d.sessions} · 대기 작업 ${d.jobs_queued} · 예약 확인 ${d.scheduler_tick ? kst(d.scheduler_tick) : '—'}`)),
      grid(['예약 작업', '마지막 실행', '상태'], o.items.map((x) => [x.label, x.last_at ? `${kst(x.last_at)} (${x.age_days}일 전)` : '기록 없음', chip(x.stale ? '확인 필요' : '정상', x.stale ? 'bad' : 'ok')]), { cls: 'ops-tbl', sort: { key: 'ops', cols: ['text', null, 'text'] } }),
      h('details', { class: 'tableview' }, h('summary', {}, '표별 건수'), grid(['표', '건수'], Object.entries(d.tables).map(([t, n]) => [t, n == null ? '—' : n.toLocaleString()]), { num: [1], sort: { key: 'db-tables', cols: ['text', 'num'] } })),
      diagHint());
  });
  load();
  return h('div', { class: 'card', id: 'diag' }, h('div', { class: 'panel-h' }, h('h2', {}, '진단'), btn('새로 고침', load, 'small')), body);
}
const diagHint = () => h('p', { class: 'muted small' }, '예약 작업은 서버가 켜져 있는 동안 하루 한 번(02:30 이후) 돕니다. 이틀 넘게 기록이 없으면 서버가 밤에 꺼져 있었는지 확인하세요. 큰 DB를 줄이려면 서버를 끄고 python pc/pc_tool.py vacuum.');
function summarizeDetail(raw, entity) {
  if (!raw) return '';
  let d; try { d = JSON.parse(raw); } catch { return String(raw).slice(0, 120); }
  if (typeof d !== 'object' || d == null) return String(d);
  const nameOf = (list, id) => (list || []).find((x) => x.id === id)?.name || String(id).slice(0, 8);
  const val = (k, v) => {
    if (entity === 'numbered_label' && k === 'from' && v === null) return '등록 전';
    if (typeof v === 'boolean') return v ? '예' : '아니오';
    if (k === 'crew_id') return nameOf(boot.crews, v);
    if (k.endsWith('dong_id')) return nameOf(boot.dongs, v);
    if (Array.isArray(v)) return v.map((x) => (k.endsWith('dong_ids') || entity === 'dong' ? nameOf(boot.dongs, x) : FIELD[x] || (typeof x === 'object' ? JSON.stringify(x) : x))).join('·').slice(0, 60);
    if (k === 'depot') return '지정함';
    if (k === 'action') return ACTION[v] || v;
    if (k === 'cause') return REFUND_CAUSE[v] || v;
    if (k === 'origin') return v === 'FIELD' ? '현장' : v;
    if (entity === 'request' && ['from', 'to', 'was', 'status'].includes(k) && STATUS[v]) return STATUS[v];
    if (entity === 'request_followup' && k === 'status') return { OPEN: '대기', IN_PROGRESS: '처리 중', DONE: '조치 완료' }[v] || v;
    if (k === 'role') return ROLE[v] || v;
    if (k === 'fee_rate_id') { const r = BUILTIN_FEES.rows.find((x) => x.id === v); return r ? `${r.name} ${r.spec}` : v; }
    if (typeof v === 'object') return summarizeDetail(JSON.stringify(v), entity);
    const t = String(v);
    return /^[0-9a-f]{8}-[0-9a-f-]{27}$/i.test(t) ? t.slice(0, 8) : t.slice(0, 60);
  };
  // 빈 값과 프로그램이 대조하는 값(해시·내부 번호)은 보이지 않는다. 배출표의 이전 상태가 빈 것은 '등록 전'이라는 뜻이다.
  const blank = (k, v) => (v == null || v === '' || (typeof v === 'object' && !Object.keys(v).length)) && !(entity === 'numbered_label' && k === 'from');
  const hidden = ['name', 'phone', 'address', 'memo', 'location_note', 'sha256', 'digest', 'source_event', 'legacy_change_id', 'stop_versions', 'id', 'assignee_id', 'guest_entry'];
  return Object.entries(d).filter(([k, v]) => !hidden.includes(k) && !blank(k, v) && !/^[0-9a-f]{32,}$/.test(v)).slice(0, 7)
    .map(([k, v]) => `${KEY[k] || RECON[k] || k}: ${val(k, v)}`).join(' · ');
}

// ------------------------------------------------------------ 품목 고르기

export {
  KEY, ROLE, diagCard, diagHint, screenMe, screenUsers, summarizeDetail,
};
