import { api, btn, chip, h, sessionOwner, sortable } from '../core.js';

const number = new Intl.NumberFormat('ko-KR', { maximumFractionDigits: 8 });
const measures = [
  { key: 'm3', name: '부피', unit: 'm³', base: 'estimate', saved: 'override', max: 20, step: 'any' },
  { key: 'kg', name: '무게', unit: 'kg', base: 'kg', saved: 'override_kg', max: 30000, step: '0.001' },
];
const normalized = (text) => text.normalize('NFKC').toLocaleLowerCase('ko').replace(/\s+/g, '');
const measured = (value, unit) => `${number.format(value)} ${unit}`;

function measurementCount(day, key) {
  const count = day[key + '_measurements'];
  if (Number.isInteger(count)) return count;
  // 이전 응답의 하루 합계만으로는 여러 차례 하차 중 몇 회를 측정했는지 알 수 없다.
  if (day['rec_' + key] == null) return 0;
  return day.unloads === 1 ? 1 : null;
}

function recordedAmount(value, unit, count, unloads) {
  if (count === 0 || value == null) return '미기록';
  const amount = measured(value, unit);
  if (count == null) return amount + ' · 기록 횟수 미제공';
  return count < unloads ? `${amount} · 일부 기록 · ${count}/${unloads}회` : amount;
}

function unloadReport(report) {
  const { days } = report;
  const totalUnloads = days.reduce((total, day) => total + day.unloads, 0);
  const headings = (labels) => h('thead', {}, h('tr', {}, labels.map((label) => h('th', { scope: 'col' }, label))));
  const summaries = measures.map(({ key, name, unit }) => {
    const counts = days.map((day) => measurementCount(day, key));
    const count = counts.includes(null) ? null : counts.reduce((sum, n) => sum + n, 0);
    const included = days.filter((day, i) => counts[i] === day.unloads && day['est_' + key] > 0).length;
    let ratio = '비교할 날 없음';
    if (count == null) ratio = '비율 확인 불가';
    else if (included && report[key + '_pct'] != null) ratio = `${report[key + '_pct']}% · ${included}/${days.length}일`;
    return h('tr', {}, h('th', { scope: 'row' }, name), h('td', {}, measured(report['est_' + key], unit)),
      h('td', {}, recordedAmount(report['rec_' + key], unit, count, totalUnloads)), h('td', {}, ratio));
  });
  const daily = days.map((day) => {
    const cells = measures.flatMap(({ key, unit }) => {
      const estimate = day['est_' + key], value = day['rec_' + key], count = measurementCount(day, key);
      let detail = recordedAmount(value, unit, count, day.unloads);
      if (count === day.unloads && value != null) detail += estimate > 0 ? ' · 비율 포함' : ' · 추정량 0';
      return [h('td', {}, number.format(estimate)), h('td', { 'data-sort': value ?? '' }, detail)];
    });
    return h('tr', {}, h('td', {}, day.date), h('td', {}, `${day.unloads}회`), cells);
  });
  return [
    h('h3', {}, `추정치 ↔ 하차 기록 (${report.start} ~ ${report.end})`),
    h('div', { class: 'tablewrap' }, h('table', { 'aria-label': '기간 적재량 비교' },
      headings(['항목', '기간 추정 합계', '하차 기록 합계', '비교일 실측/추정']), h('tbody', {}, summaries))),
    h('p', { class: 'muted small' }, '비율은 해당 항목을 모든 하차에서 측정했고 추정량이 0보다 큰 날의 실측 합계를 추정 합계로 나눈 값입니다. 일수는 비교에 포함된 날/하차 기록이 있는 날입니다.'),
    h('div', { class: 'tablewrap' }, sortable(h('table', { 'aria-label': '날짜별 하차 기록' },
      headings(['날짜', '하차', '추정 m³', '기록 m³', '추정 kg', '기록 kg']), h('tbody', {}, daily)),
      { key: 'load-check', cols: ['date', 'num', 'num', 'num', 'num', 'num'] })),
    h('p', { class: 'muted small' }, '여러 품목을 함께 내린 합계입니다. 실측량이 추정량의 70% 미만이거나 130%를 넘으면 자주 쓰는 품목을 실측해 보정하세요. 재방문 건이 섞이면 근사치입니다.'),
  ];
}

export function volumeCard() {
  const owner = sessionOwner();
  const read = (path) => api(path, { timeoutMs: 15000, _prefsOwner: owner });
  let rows = [], selected = null, busy = false;
  const drafts = new Map();
  const search = h('input', { type: 'search', id: 'load-search', placeholder: '예: 장롱 90cm' });
  const scope = h('select', { id: 'load-scope' },
    h('option', { value: 'all' }, '전체 품목'), h('option', { value: 'frequent' }, '자주 쓰는 품목'),
    h('option', { value: 'adjusted' }, '보정한 품목'));
  const category = h('select', { id: 'load-category' });
  const choices = h('select', { id: 'load-choices', size: 7, 'aria-label': '규격 선택' });
  const count = h('span', { class: 'muted small' });
  const empty = h('p', { class: 'muted', role: 'status' });
  const title = h('h3', {}), itemInfo = h('p', { class: 'item-load-info' });
  const qty = h('input', { id: 'load-qty', type: 'number', min: 1, step: 1, value: 1 });
  const quantityUnit = h('span', {});
  const comparison = h('div', { class: 'item-load-comparison', role: 'status' });
  const status = h('p', { class: 'small', role: 'status' });
  const save = btn('보정값 저장', () => void saveItem(), 'primary');
  const recheck = btn('현재 보정값 다시 확인', () => void recheckItem(), 'small', { hidden: true });
  const inputs = new Map();
  const metricFields = measures.map((metric) => {
    const { key, name, unit, max, step } = metric;
    const input = h('input', { id: 'load-' + key, type: 'number', step, min: 0, max,
      placeholder: '실측값', 'aria-describedby': 'load-note-' + key });
    const note = h('p', { id: 'load-note-' + key, class: 'small muted' });
    const restore = btn(name + ' 기준값 복원', () => {
      input.value = ''; edit(metric); input.focus();
    }, 'small');
    const error = h('span', { class: 'err small', id: 'load-error-' + key });
    inputs.set(key, { input, note, restore, error });
    input.addEventListener('input', () => edit(metric));
    return h('div', { class: 'item-load-measure' }, h('label', { for: input.id }, `${name} 보정값 (${unit})`),
      h('div', { class: 'item-load-value' }, input, restore), note, error);
  });
  const editor = h('div', { class: 'item-load-editor', hidden: true }, title, itemInfo,
    h('div', { class: 'item-load-metrics' }, metricFields),
    h('div', { class: 'item-load-preview', role: 'group', 'aria-label': '수량별 적재량 미리보기' },
      h('div', { class: 'item-load-quantity' }, h('label', { for: qty.id }, '미리보기 수량'), qty, quantityUnit), comparison),
    h('div', { class: 'row' }, save, recheck));
  const catalogStatus = h('div', { role: 'status' });
  const filterField = (label, control) => h('div', { class: 'item-load-filter' }, h('label', { for: control.id }, label), control);
  const filters = h('div', { class: 'item-load-filters' }, filterField('품목·규격 검색', search),
    filterField('표시 범위', scope), filterField('품목 분류', category));
  const workspace = h('div', { hidden: true }, filters,
    h('div', { class: 'item-load-workspace' }, h('div', { class: 'item-load-list' },
      h('div', { class: 'row' }, h('label', { for: choices.id }, '규격 선택'), count), choices, empty), editor), status);
  const records = h('div', { class: 'load-check' });
  const card = h('section', { class: 'card item-load', 'aria-labelledby': 'item-load-heading' },
    h('h2', { id: 'item-load-heading' }, '품목별 적재량 보정'),
    h('p', { class: 'muted' }, '한 단위의 실측 부피나 무게를 저장하면 다음 노선 계산에 적용됩니다.'),
    catalogStatus, workspace, records);

  function draft() {
    if (!drafts.has(selected.fee_rate_id)) drafts.set(selected.fee_rate_id, { qty: '1' });
    return drafts.get(selected.fee_rate_id);
  }
  function showStatus(message = '', failed = false) {
    status.textContent = message; status.className = failed ? 'err small' : 'small';
    status.setAttribute('role', failed ? 'alert' : 'status');
  }
  function markDrafts() {
    card.dataset.uxDirty = String([...drafts.values()].some((d) => measures.some((m) => Object.hasOwn(d, m.key))));
  }
  function drawList() {
    const words = search.value.trim().split(/\s+/).filter(Boolean).map(normalized);
    const visible = rows.filter((row) => {
      if (scope.value === 'frequent' && !row.frequent) return false;
      if (scope.value === 'adjusted' && row.override == null && row.override_kg == null) return false;
      if (category.value && category.value !== row.category) return false;
      const searchable = normalized([row.name, row.spec, row.category, row.unit_label].join(' '));
      return words.every((word) => searchable.includes(word));
    });
    choices.replaceChildren(...visible.map((row) =>
      h('option', { value: row.fee_rate_id }, [row.name, row.spec].filter(Boolean).join(' · '))));
    const previous = selected;
    selected = visible.find((row) => row.fee_rate_id === previous?.fee_rate_id) || visible[0] || null;
    if (selected) choices.value = selected.fee_rate_id;
    choices.hidden = !selected;
    choices.size = Math.min(7, Math.max(2, visible.length));
    count.textContent = `${visible.length}개 규격`;
    empty.hidden = !!selected;
    empty.textContent = words.length || category.value ? '검색 조건에 맞는 규격이 없습니다.'
      : scope.value === 'adjusted' ? '보정한 품목이 없습니다.'
      : scope.value === 'frequent' ? '접수에 사용한 품목이 없습니다.' : '품목표가 비어 있습니다.';
    editor.hidden = !selected;
    if (selected) drawEditor();
    if (previous !== selected) showStatus(drafts.get(selected?.fee_rate_id)?.conflict ? '현재 보정값을 다시 확인해 주세요.' : '');
  }
  function drawEditor() {
    const current = draft();
    title.textContent = [selected.name, selected.spec].filter(Boolean).join(' · ');
    itemInfo.replaceChildren(h('span', {}, `${selected.category} · 단위 ${selected.unit_label}`),
      ...(selected.tags || []).map((tag) => chip(tag)));
    for (const metric of measures) {
      const { input, note } = inputs.get(metric.key);
      input.value = current[metric.key] ?? selected[metric.saved] ?? '';
      const base = measured(selected[metric.base], metric.unit);
      const value = measured(selected[metric.saved] ?? selected[metric.base], metric.unit);
      note.textContent = selected[metric.saved] == null ? `기준값 적용 ${base}` : `기준 ${base} · 현재 적용 ${value}`;
    }
    qty.value = current.qty;
    quantityUnit.textContent = selected.unit_label;
    updatePreview();
  }
  function edit(metric) {
    const current = draft(), input = inputs.get(metric.key).input;
    const value = input.value === '' ? null : input.valueAsNumber;
    // 숫자 입력기의 미완성 부호·지수도 value가 비어 있다. 명시적으로 지운 경우만 기준값 복원으로 보관한다.
    if (input.validity.badInput || value === (selected[metric.saved] ?? null)) delete current[metric.key];
    else current[metric.key] = input.value;
    if (!current.conflict) showStatus();
    markDrafts(); updatePreview();
  }
  function updatePreview() {
    const current = draft(), total = qty.valueAsNumber;
    let valid = true, changed = false;
    const sums = [], base = [];
    for (const metric of measures) {
      const { input, error, restore } = inputs.get(metric.key);
      const value = input.value === '' ? null : input.valueAsNumber;
      const invalid = !input.validity.valid || (value !== null && (!Number.isFinite(value) || value <= 0));
      input.setAttribute('aria-invalid', String(invalid));
      error.textContent = invalid ? `0보다 크고 ${number.format(metric.max)} ${metric.unit} 이하로 입력하세요.` : '';
      if (invalid && input.validity.stepMismatch) error.textContent = '무게는 소수점 셋째 자리까지 입력하세요.';
      input.setAttribute('aria-describedby', 'load-note-' + metric.key + (invalid ? ' ' + error.id : ''));
      restore.disabled = busy || (selected[metric.saved] == null && !input.value && !input.validity.badInput);
      valid &&= !invalid;
      changed ||= value !== (selected[metric.saved] ?? null);
      base.push(measured(selected[metric.base] * total, metric.unit));
      sums.push(measured((value ?? selected[metric.base]) * total, metric.unit));
    }
    const validQty = Number.isSafeInteger(total) && total > 0;
    qty.setAttribute('aria-invalid', String(!validQty));
    if (valid && validQty) {
      const unit = selected.unit_label;
      const label = unit.endsWith('당') ? `${unit} × ${number.format(total)}` : number.format(total) + unit;
      comparison.replaceChildren(h('span', { class: 'muted small' }, `기준표 ${label} · ${base.join(' · ')}`),
        h('strong', {}, `입력값 적용 ${label} · ${sums.join(' · ')}`));
    } else {
      comparison.textContent = validQty ? '보정값을 확인하면 합계를 계산합니다.' : '미리보기 수량을 1 이상의 정수로 입력하세요.';
    }
    save.disabled = busy || !valid || !changed || !!current.conflict;
    recheck.hidden = !current.conflict;
    recheck.disabled = busy;
  }
  function setBusy(value) {
    busy = value;
    for (const el of [search, scope, category, choices, qty, ...[...inputs.values()].map((f) => f.input)]) el.disabled = value;
    if (selected) updatePreview();
  }
  async function saveItem() {
    if (busy || save.disabled || !selected) return;
    const current = draft(), body = { fee_rate_id: selected.fee_rate_id, expected: {} };
    for (const metric of measures) {
      const input = inputs.get(metric.key).input;
      const value = input.value === '' ? null : input.valueAsNumber;
      if (value !== (selected[metric.saved] ?? null)) {
        body[metric.key] = value;
        body.expected[metric.key] = selected[metric.saved] ?? null;
      }
    }
    const restoreFocus = document.activeElement === save;
    setBusy(true); showStatus('저장 중입니다.');
    try {
      const saved = await api('volumes', { method: 'POST', body, _prefsOwner: owner });
      for (const metric of measures) {
        selected[metric.saved] = saved[metric.saved];
        delete current[metric.key];
      }
      const savedLabel = selected.name;
      markDrafts(); drawList(); showStatus(`${savedLabel} 보정값을 저장했습니다.`);
      void refreshRecords();
    } catch (e) {
      if (e.status === 409) {
        current.conflict = true;
        showStatus('다른 담당자가 이 규격의 보정값을 변경했습니다. 현재 보정값을 다시 확인한 뒤 저장하세요.', true);
      } else showStatus(e.message, true);
    } finally {
      setBusy(false);
      if (restoreFocus && card.isConnected && document.activeElement === document.body) {
        (selected ? inputs.get(Object.keys(body.expected)[0]).input : scope).focus({ preventScroll: true });
      }
    }
  }
  async function recheckItem() {
    if (busy || !selected || !draft().conflict) return;
    setBusy(true);
    try {
      const current = draft();
      const latest = (await read('volumes?all=1')).find((row) => row.fee_rate_id === selected.fee_rate_id);
      if (!latest) throw new Error('현재 규격을 찾을 수 없습니다. 품목 목록을 다시 열어 주세요.');
      Object.assign(selected, latest);
      for (const metric of measures) {
        if (Object.hasOwn(current, metric.key)) {
          const typed = current[metric.key] === '' ? null : Number(current[metric.key]);
          if (typed === (latest[metric.saved] ?? null)) delete current[metric.key];
        }
      }
      delete current.conflict; markDrafts();
      drawEditor(); showStatus('현재 적용값을 다시 확인했습니다. 입력한 보정값을 비교해 주세요.');
    } catch (e) { showStatus(e.message, true); }
    finally { setBusy(false); }
  }
  async function loadCatalog() {
    catalogStatus.textContent = '품목 목록을 불러오는 중입니다.';
    try {
      rows = await read('volumes?all=1');
      const categories = [...new Set(rows.map((r) => r.category))].sort((a, b) => a.localeCompare(b, 'ko'));
      category.replaceChildren(h('option', { value: '' }, '전체 분류'), ...categories.map((name) => h('option', { value: name }, name)));
      catalogStatus.replaceChildren(); workspace.hidden = false; drawList();
    } catch (e) {
      catalogStatus.replaceChildren(h('span', { class: 'err' }, e.message), ' ', btn('품목 목록 다시 불러오기', loadCatalog, 'small'));
    }
  }
  let recordsRevision = 0;
  async function refreshRecords() {
    const revision = ++recordsRevision;
    records.textContent = '최근 30일 하차 기록을 불러오는 중입니다.';
    try {
      const r = await read('load-check');
      if (revision !== recordsRevision) return;
      if (!r.days.length) {
        records.textContent = '최근 30일 하차 기록이 없습니다. 하차 기록에 실측 부피나 계근표 중량을 남기면 추정량과 비교할 수 있습니다.';
        return;
      }
      records.replaceChildren(...unloadReport(r));
    } catch (e) {
      if (revision === recordsRevision) records.replaceChildren(h('span', { class: 'err' }, e.message), ' ', btn('하차 기록 다시 불러오기', refreshRecords, 'small'));
    }
  }
  search.addEventListener('input', drawList);
  scope.addEventListener('change', drawList);
  category.addEventListener('change', drawList);
  choices.addEventListener('change', () => {
    selected = rows.find((row) => row.fee_rate_id === choices.value);
    drawEditor(); showStatus(draft().conflict ? '현재 보정값을 다시 확인해 주세요.' : '');
  });
  qty.addEventListener('input', () => { draft().qty = qty.value; updatePreview(); });
  void loadCatalog(); void refreshRecords();
  return card;
}
