// 동별 실적은 분석을 열었을 때 담당 범위의 집계만 조회한다.
import { api, btn, h, sessionOwner, sortable } from '../core.js';
import { moveDay } from '../date_filters.js';

const groups = [
  { title: '업무량·강도',
    note: '업무강도는 방문당 평균 작업시간입니다. 총 현장작업시간과 적재량은 실제 수거 수량과 품목별 기준으로 추정합니다.',
    basis: '한 접수에서 같은 날 기록한 현장 결과를 방문 1회로 셉니다. 이사 등 추가 현장시간은 접수별 첫 수거일에 한 번 더합니다. 이동·하차 시간은 제외합니다. 수거 수량은 품목별 단위를 합산한 값입니다.',
    fields: [['visits', '방문', '회'], ['work_min', '총 현장작업시간', '분'], ['min_per_visit', '방문당 작업시간', '분'],
      ['heavy_visits', '2인·장비 취급 방문', '회'], ['extra_min', '추가 현장시간', '분'], ['volume_m3', '추정 적재량', '㎥'], ['units', '수거 수량', '']] },
  { title: '수거 실적',
    note: '선택 기간에 접수된 건의 현재 처리 상태입니다. 완료율은 취소를 제외한 접수 중 수거 완료 비율이며, 평균 처리일수는 완료 건의 접수일부터 완료일까지입니다.',
    fields: [['received', '접수', '건'], ['done', '완료', '건'], ['partial', '부분수거', '건'], ['not_collected', '미수거', '건'],
      ['on_hold', '보류', '건'], ['cancelled', '취소', '건'], ['done_rate', '완료율', '%'], ['lead_days', '평균 처리일수', '일']] },
  { title: '배출표·수납',
    note: '배출표 사용은 사용일 기준이며, 잔여는 오늘 사용 가능한 재고입니다. 수납·환불은 실제 납부·환불일 기준입니다.',
    basis: '부과·미납은 기간 안에 접수되고 현장 결과가 있는 건의 현재 확정액입니다. 부과액이 아직 정해지지 않은 건수는 금액 미확정 열에서 확인하세요.',
    fields: [['label_used', '배출표 사용', '장'], ['stock', '현재 잔여', '장'], ['levied', '부과', '원'], ['unpaid', '미납', '원'],
      ['pay', '수납', '원'], ['refund', '환불', '원'], ['net', '순수납', '원'], ['amount_pending', '금액 미확정', '건']] },
];
const number = new Intl.NumberFormat('ko-KR', { maximumFractionDigits: 2 });

function metricCell(row, [key, label, unit]) {
  const value = row.current[key], previous = row.previous[key];
  const cell = h('td', { 'data-sort': Number.isFinite(value) ? value : '' },
    Number.isFinite(value) ? number.format(value) + unit : h('span', { 'aria-label': label + ' 산출 대상 없음' }, '—'));
  if (key === 'stock') return cell;
  if (Number.isFinite(value) && Number.isFinite(previous)) {
    const diff = Math.round((value - previous) * 100) / 100;
    const text = (diff > 0 ? '+' : diff < 0 ? '−' : '') + number.format(Math.abs(diff)) + (unit === '%' ? '%p' : unit);
    cell.append(h('small', { title: '비교 기간 ' + number.format(previous) + unit }, text));
  } else {
    cell.append(h('small', {}, '비교 불가'));
  }
  return cell;
}

export function dongPerformance({ getScope, isCurrent, owner }) {
  let mode = 'month', group = groups[0], report = null, sequence = 0;
  let scope = getScope();
  const session = sessionOwner();
  const start = h('input', { type: 'date', required: true, 'aria-label': '분석 시작일' });
  const end = h('input', { type: 'date', required: true, 'aria-label': '분석 종료일' });
  const result = h('div', { class: 'dw-analysis-result' });
  const message = h('p', { class: 'muted small', role: 'status' });
  const month = btn('이번 달', () => preset('month'), 'small');
  const last = btn('지난달', () => preset('last'), 'small');
  const buttons = groups.map(item => btn(item.title, () => {
    group = item;
    draw();
  }, 'small'));
  const panel = h('section', { class: 'dw-analysis dw-table-card', id: 'dw-performance', hidden: true,
    'aria-label': '동별 실적 분석', 'data-dong-owner': owner },
  h('div', { class: 'dw-section-head' }, h('h2', {}, '동별 실적 분석')),
  h('div', { class: 'dw-analysis-controls' },
    h('div', { class: 'row', role: 'group', 'aria-label': '분석 기간 빠른 선택' }, month, last),
    h('form', { class: 'row', onsubmit: event => { event.preventDefault(); load(); } },
      h('label', {}, '시작일 ', start), h('label', {}, '종료일 ', end),
      h('button', { type: 'submit', class: 'small' }, '기간 조회'))),
  h('div', { class: 'dw-analysis-views row', role: 'group', 'aria-label': '실적 지표 선택' }, ...buttons),
  message, result);
  const toggle = btn('실적 분석', () => {
    if (panel.hidden) refreshScope();
    panel.hidden = !panel.hidden;
    toggle.setAttribute('aria-expanded', String(!panel.hidden));
    if (panel.hidden) { clear(); return; }
    load();
  }, '', { 'aria-expanded': 'false', 'aria-controls': panel.id });

  function clear() {
    sequence++;
    report = null;
    message.textContent = '';
    result.replaceChildren();
    result.removeAttribute('aria-busy');
  }
  function updatePreset() {
    month.setAttribute('aria-pressed', String(mode === 'month'));
    last.setAttribute('aria-pressed', String(mode === 'last'));
    if (mode === 'custom') return;
    const first = scope.date.slice(0, 8) + '01';
    end.value = mode === 'month' ? scope.date : moveDay(first, -1);
    start.value = end.value.slice(0, 8) + '01';
  }
  function preset(value) {
    mode = value;
    updatePreset();
    load();
  }
  function refreshScope() {
    const next = getScope();
    if (next.date === scope.date && next.dong === scope.dong) return;
    scope = next;
    updatePreset();
    if (!panel.hidden) load();
  }
  function draw() {
    buttons.forEach((button, i) => button.setAttribute('aria-pressed', String(groups[i] === group)));
    if (!report) return;
    if (!report.rows.length) {
      result.replaceChildren(h('p', { class: 'dw-idle' }, '이 범위에 표시할 행정동이 없습니다.'));
      return;
    }
    const fields = group.fields;
    const header = h('thead', {}, h('tr', {}, ...['행정동', ...fields.map(f => f[1])].map(label => h('th', { scope: 'col' }, label))));
    const body = h('tbody', {}, ...report.rows.map(row => h('tr', {},
      h('th', { scope: 'row' }, row.name), ...fields.map(field => metricCell(row, field)))));
    const table = sortable(h('table', { class: 'grid', 'aria-label': group.title + ' 동별 비교' }, header, body),
      { key: 'dong-performance-' + groups.indexOf(group), cols: ['text', ...fields.map(() => 'num')] });
    result.replaceChildren(h('p', { class: 'dw-analysis-note' }, group.note),
      ...(group.basis ? [h('details', { class: 'dw-analysis-basis' }, h('summary', {}, '산정 기준'), h('p', {}, group.basis))] : []),
      ...(group === groups[0] && report.rows.every(row => row.current.visits === 0)
        ? [h('p', { class: 'dw-idle' }, '조회 기간에 기록된 방문이 없습니다.')] : []),
      h('p', { class: 'muted small' }, '각 칸의 윗줄은 조회 기간 실적, 아랫줄은 비교 기간 대비 증감입니다.'),
      h('div', { class: 'tablewrap', tabindex: 0, role: 'group', 'aria-label': group.title + ' 비교 표' }, table));
  }
  async function load() {
    clear();
    if (panel.hidden || !isCurrent() || session !== sessionOwner()) return;
    if (!start.value || !end.value || start.value > end.value) {
      result.replaceChildren(h('p', { class: 'notice bad', role: 'alert' }, '분석 시작일과 종료일을 순서대로 선택하세요.'));
      return;
    }
    const seq = sequence, qs = new URLSearchParams({ start: start.value, end: end.value, dong: scope.dong });
    const valid = () => sequence === seq && !panel.hidden && isCurrent() && session === sessionOwner();
    message.textContent = '실적을 불러오는 중…';
    result.setAttribute('aria-busy', 'true');
    try {
      const response = await api('dong-work/performance?' + qs, { _prefsOwner: session });
      if (!valid()) return;
      report = response;
      message.textContent = '조회 기간 ' + report.start + ' ~ ' + report.end
        + ' · 비교 기간 ' + report.previous_start + ' ~ ' + report.previous_end;
      draw();
    } catch (error) {
      if (!valid()) return;
      message.textContent = '';
      result.replaceChildren(h('div', { class: 'notice bad', role: 'alert' },
        error.message || '실적을 불러오지 못했습니다.', ' ', btn('다시 시도', load, 'small')));
    } finally {
      if (valid()) result.removeAttribute('aria-busy');
    }
  }
  for (const input of [start, end]) input.addEventListener('input', () => {
    mode = 'custom';
    updatePreset();
    clear();
    message.textContent = '기간 조회를 눌러 변경한 기간의 실적을 확인하세요.';
  });
  updatePreset();
  draw();
  return { panel, toggle, refreshScope };
}
