import { btn, h, sheet } from '../core.js';
import { BUILTIN_FEES } from '../fees-data.js';
import { quickFeeChoices, quoteFees, searchFees, won } from '../fees.js';

const quick = quickFeeChoices(BUILTIN_FEES);
const categories = new Map();
for (const rate of BUILTIN_FEES.rows) {
  if (!categories.has(rate.category)) categories.set(rate.category, new Map());
  const names = categories.get(rate.category);
  if (!names.has(rate.name)) names.set(rate.name, []);
  names.get(rate.name).push(rate);
}
const categoryLabels = {가구류:'가구', 가전제품류:'가전', 생활용품:'생활용품'};
const priceLabel = rate => (rate.status === 'CONFIRMED' ? won(rate.price) : '단가 확인 대기') + ' / ' + rate.unit_label;

// 이름 입력, 빠른 선택, 분류 탐색이 같은 공식 규격을 그린다. 탐색만으로 초안을 바꾸지 않는다.
export function feeCatalogue(choose, selection = null) {
  let query = '', group = null, limit = 6;
  const select = h('select', {'aria-label':'품목 분류'}, h('option', {value:''}, '자주 찾는 품목'),
    ...Array.from(categories.keys(), cat => h('option', {value:cat}, categoryLabels[cat] || cat)));
  const names = h('div', {class:'guest-fee-names', role:'group'});
  const results = h('div', {class:'guest-fee-results'});
  const again = btn('다른 품목 고르기', () => {
    group = null; draw(); names.querySelector('button')?.focus();
  }, 'ghost guest-fee-again');
  const browse = h('div', {class:'guest-fee-browse'}, h('label', {}, '품목 분류', select), names, again);

  function refreshSelection() {
    if (!selection) return;
    for (const button of results.querySelectorAll('button[data-rate]')) {
      const id = button.dataset.rate;
      const picked = selection.has(id), existing = selection.existing.has(id);
      button.setAttribute('aria-pressed', String(picked));
      button.disabled = existing || (!picked && selection.full());
      button.classList.toggle('guest-fee-existing', existing);
      button.querySelector('.guest-fee-mark').textContent = existing ? '담음' : picked ? '✓' : '';
    }
  }
  function draw() {
    const typing = !!query.trim();
    browse.hidden = typing && !selection;
    names.hidden = typing || !!group;
    again.hidden = typing || !group;
    if (!typing && !group) {
      const category = select.value;
      const options = category ? Array.from(categories.get(category), ([label, rows]) => ({label, rows})) : quick;
      names.setAttribute('aria-label', category ? '분류별 품목' : '자주 찾는 품목');
      names.replaceChildren(...options.map(option => btn(option.label, () => {
        group = option.rows; limit = group.length; draw();
        (results.querySelector('button:not(:disabled)') || again).focus();
      }, 'ghost')));
    }
    const matches = typing ? searchFees(BUILTIN_FEES, query) : group || [];
    const groups = new Map();
    for (const rate of matches.slice(0, limit)) {
      const key = JSON.stringify([rate.category, rate.name]);
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(rate);
    }
    results.replaceChildren();
    if (typing && !matches.length) {
      results.append(h('p', {class:'small'}, selection ? '일치하는 공식 품목이 없습니다.' : '직접 입력 품목 · PC에서 단가 확인'));
    }
    for (const rates of groups.values()) {
      const rows = h('div', {class:'guest-fee-rates'}, h('strong', {class:'guest-fee-group-name'}, rates[0].name));
      for (const rate of rates) {
        const spec = rate.spec || rate.name;
        const label = [rate.name, rate.spec, priceLabel(rate), selection?.existing.has(rate.id) ? '이미 담은 규격' : ''];
        const button = btn([h('span', {class:'guest-fee-spec'}, spec), h('span', {class:'guest-fee-price'}, priceLabel(rate)),
          selection ? h('small', {class:'guest-fee-mark', 'aria-hidden':'true'}) : null], () => choose(rate), 'ghost guest-fee-option',
          {'data-rate':rate.id, 'aria-label':label.filter(Boolean).join(' · ')});
        rows.append(button);
      }
      results.append(rows);
    }
    if (matches.length > limit) results.append(btn('규격 더 보기', () => {
      const next = matches[limit].id;
      limit += 12; draw();
      results.querySelector('[data-rate="' + CSS.escape(next) + '"]')?.focus();
    }, 'ghost'));
    refreshSelection();
  }
  select.addEventListener('change', () => {
    query = ''; group = null; selection?.clearSearch(); draw();
  });
  function search(text) {
    query = text; group = null; limit = 6; select.value = ''; draw();
  }
  draw();
  return {element:h('div', {class:'guest-fee-catalogue'}, browse, results), search, refreshSelection};
}

export async function pickSeveralFees(existing, capacity) {
  const picked = new Map();
  const search = h('input', {type:'search', 'aria-label':'품목 검색', placeholder:'품목명·초성 검색', autocomplete:'off'});
  const count = h('span'), selectionTitle = h('summary'), selectedRows = h('ul');
  const selected = h('details', {class:'guest-fee-selected'}, selectionTitle, selectedRows);
  const limitNote = h('p', {class:'small', role:'status', hidden:true}, '한 기록에 100개까지 담을 수 있습니다.');
  const catalogue = feeCatalogue(rate => {
    if (picked.has(rate.id)) picked.delete(rate.id);
    else if (!existing.has(rate.id) && picked.size < capacity) picked.set(rate.id, rate);
    refresh();
  }, {existing, has:id => picked.has(id), full:() => picked.size >= capacity, clearSearch:() => { search.value = ''; }});
  function refresh() {
    count.textContent = picked.size + '개 담기';
    const confirm = count.closest('button');
    if (confirm) {
      confirm.disabled = !picked.size;
      confirm.setAttribute('aria-label', '선택한 ' + count.textContent);
    }
    const rates = [...picked.values()];
    const quote = quoteFees(BUILTIN_FEES, rates.map(r => ({fee_rate_id:r.id, qty:1})));
    const amount = quote.pendingCount ? '확정 소계 ' + won(quote.confirmedSubtotal) + ' · 단가 확인 대기 ' + quote.pendingCount + '종' : won(quote.total);
    selected.hidden = !rates.length;
    selectionTitle.textContent = '선택 ' + picked.size + '개 · ' + amount;
    selectedRows.replaceChildren(...rates.map(rate => {
      const name = [rate.name, rate.spec].filter(Boolean).join(' ');
      return h('li', {}, h('span', {}, name), btn('해제', () => {
        picked.delete(rate.id); refresh();
        (picked.size ? selectionTitle : search).focus();
      }, 'ghost', {'aria-label':name + ' 선택 해제'}));
    }));
    limitNote.hidden = picked.size < capacity;
    catalogue.refreshSelection();
  }
  search.addEventListener('input', () => catalogue.search(search.value));
  const answer = sheet({title:'여러 품목 담기', body:h('div', {class:'guest-fee-dialog'}, search, catalogue.element, selected, limitNote),
    choices:[{label:count, value:true, cls:'primary'}], cancel:'취소'});
  refresh();
  return await answer ? [...picked.values()] : [];
}
