import { btn, go, h } from '../core.js';
import { unb64 } from '../backup.js';
import { draftForKind, workDrafts } from '../guest-work.js';
import { viewPhoto } from '../widgets.js';

export const recordsRoute = '#/guest-list/records';
export const fieldIntakeRoute = '#/guest-list/intake';
const stages = ['파일에 담기 전', 'PC 확인 대기', 'PC 반영 확인'];
export const recordGroupName = group => group.local_intake ? '배차 없는 현장 접수' : group.crew;
export const recordGroupDate = group => group.local_intake ? group.work_date : group.work_date+' · 발급 '+group.issue_no+'번';

export function retainedRecords(groups, today) {
  return groups.filter(g => (!g.closed && (g.entries.length || workDrafts(g).length || g.delivery)) ||
    (g.archivedCount && g.work_date >= today));
}

export function frozenDraft(group, draft) {
  if (!draft) return false;
  if (draft.kind === 'collection' && group.archivedStops?.includes(draft.seq)) return true;
  return group.entries.slice(0, group.exported || 0).some(entry => entry.id === draft.id ||
    (draft.kind === 'collection' && entry.kind === 'collection' && draft.seq === entry.seq));
}

const canResumeDraft = (group, draft) => !group.closed && !group.delivery && !frozenDraft(group, draft);
export const draftName = (group, draft) => draft.kind === 'collection' ? draft.seq + '번 수거 결과' :
  draft.kind !== 'intake' ? '하차 기록' : draftForKind(group,'intakeEdit') === draft ? '현장 접수 수정' : '현장 접수';

export function recordSummary(groups, today) {
  const kept = retainedRecords(groups, today);
  const drafts = kept.flatMap(group => workDrafts(group).filter(draft => canResumeDraft(group, draft))
    .map(draft => ({group, draft})));
  const single = drafts.length === 1 ? drafts[0] : null;
  return {
    available:kept.length > 0, count:kept.reduce((n, g) => n + (g.closed ? 0 : g.entries.length + workDrafts(g).length), 0),
    hasLocalIntakes:kept.some(g => g.local_intake),
    drafts:drafts.length,
    single:single && {ticket:single.group.ticket, id:single.draft.id,
      label:[recordGroupName(single.group), recordGroupDate(single.group), draftName(single.group, single.draft)].join(' · ')},
  };
}

function stageIndex(group, index, acknowledged) {
  if (index >= (group.exported || 0)) return 0;
  return acknowledged.has(group.entries[index].id) ? 2 : 1;
}
export const recordStage = (group, index, acknowledged) => stages[stageIndex(group, index, acknowledged)];

export function savedCollection(entry, stop, result, stage, edit) {
  function quantity(label, confirmed, collected, unit = '') {
    return h('li', {}, h('strong', {}, label), h('span', {}, '현장 확인 ' + confirmed + unit + ' · 수거 ' + collected + unit));
  }
  const items = entry.qty.map((qty, i) => {
    const item = stop?.items[i];
    const label = item ? [item.name, item.spec].filter(Boolean).join(' · ') : '배차 품목 ' + (i + 1);
    return quantity(label, entry.confirmed[i], qty, item?.unit);
  });
  for (const item of entry.additions) items.push(quantity('현장 추가 · ' + item.name, item.qty, item.collected));
  const photos = [];
  for (const [phase, label] of [['BEFORE', '수거 전 사진'], ['AFTER', '수거 후 사진']]) {
    const photo = entry.photos?.find(p => p.phase === phase);
    if (photo) photos.push(btn(label + ' 보기', event => {
      const opener = event.currentTarget;
      viewPhoto(entry.seq + '번 · ' + label, () => unb64(photo.jpeg), () => opener.isConnected);
    }, 'ghost', {'aria-haspopup':'dialog'}));
  }
  return h('li', {}, h('details', {class:'record-collection', 'data-record-id':entry.id},
    h('summary', {}, entry.seq + '번 수거 결과 · ' + result + ' · ' + stage),
    h('ul', {'aria-label':'저장한 수거 수량'}, items), entry.reason ? h('p', {}, '사유 · ' + entry.reason) : null,
    photos.length ? h('div', {class:'record-photos', role:'group', 'aria-label':'저장한 수거 사진'}, photos) :
      h('p', {class:'small'}, '첨부한 사진이 없습니다.'), edit));
}

export function showRecordDirectory(body, {groups, today, filters, openDraft, detailsFor, focusTicket, focusEntry}) {
  const ordered = retainedRecords(groups, today).sort((a, b) => b.work_date.localeCompare(a.work_date) ||
    recordGroupName(a).localeCompare(recordGroupName(b), 'ko') || (b.issue_no || 0) - (a.issue_no || 0));
  const results = h('div', {class:'record-groups'});
  const count = h('p', {class:'small record-group-count', role:'status'});
  const dispatch = btn('배차와 현장 기록', () => go('#/guest-list'), 'ghost big');
  const addIntake = btn('현장 접수 추가', () => go(fieldIntakeRoute), 'big');
  function selector(label, key, all, values) {
    if (!values.includes(filters[key])) filters[key] = '';
    const id = 'record-filter-' + key;
    const input = h('select', {id}, h('option', {value:''}, all), values.map(v => h('option', {value:v}, v)));
    input.value = filters[key];
    input.addEventListener('change', () => { filters[key] = input.value; showGroups(); });
    return h('div', {}, h('label', {for:id}, label), input);
  }
  function card(group, only) {
    const name = recordGroupName(group), dateLabel = recordGroupDate(group);
    const title = name + ' · ' + dateLabel;
    const heading = h('h2', {tabindex:'-1'}, name);
    const panel = h('section', {class:'card record-group', 'aria-label':title}, heading,
      h('p', {class:'small'}, dateLabel));
    if (focusTicket === group.ticket) requestAnimationFrame(() => {
      if (!heading.isConnected) return;
      const record = focusEntry && panel.querySelector('[data-record-id="' + CSS.escape(focusEntry) + '"]');
      if (record) record.open = true;
      (record?.querySelector('summary') || heading).focus();
    });
    if (group.archivedCount) panel.append(h('p', {class:'small'}, 'PC 반영 확인 후 정리한 기록 ' + group.archivedCount + '건'));
    if (group.closed) return panel;
    if (!group.delivery) {
      for (const draft of workDrafts(group)) {
        const editable = canResumeDraft(group, draft);
        panel.append(btn(draftName(group, draft) + (editable ? ' 이어쓰기' : ' 초안 확인'), () => openDraft(group, draft),
          editable ? 'primary record-resume' : 'record-resume'));
      }
    }
    if (group.delivery) panel.append(h('p', {class:'small'}, group.local_intake ?
      '접수 파일 저장이 중단되었습니다. 같은 범위를 다시 저장하세요.' : '결과 파일 전달 중 · 같은 파일을 다시 저장하거나 공유하세요.'));
    if (!group.entries.length && !group.delivery) return panel;
    if (group.local_intake) {
      panel.append(h('p', {class:'small'}, '파일에 담기 전 '+(group.entries.length-group.exported)+'건 · 파일에 담음 '+group.exported+'건'));
    } else {
      const totals = [0, 0, 0], ack = new Set(group.acknowledged);
      group.entries.forEach((entry, i) => totals[stageIndex(group, i, ack)]++);
      panel.append(h('ul', {class:'record-counts', 'aria-label':'전송 상태'},
        stages.map((label, i) => h('li', {class:totals[i] ? ['unfiled','waiting','confirmed'][i] : null}, label + ' ' + totals[i] + '건'))));
    }
    const details = h('details', {class:'record-details'}, h('summary', {}, '저장한 기록 ' + group.entries.length + '건 · 전송'));
    let loaded = false;
    function loadDetails() {
      if (loaded || !details.open) return;
      loaded = true;
      details.append(detailsFor(group));
    }
    details.open = filters.expanded.get(group.ticket) ?? (only || !!group.delivery);
    loadDetails();
    details.addEventListener('toggle', () => {
      if (!details.isConnected) return;
      filters.expanded.set(group.ticket, details.open);
      loadDetails();
    });
    panel.append(details);
    return panel;
  }
  function showGroups() {
    const matches = ordered.filter(g => (!filters.day || filters.day === g.work_date) &&
      (!filters.crew || filters.crew === recordGroupName(g)) && (!filters.draftsOnly || (!g.closed && workDrafts(g).length)));
    count.textContent = '기록 묶음 ' + matches.length + '개';
    results.replaceChildren(...(matches.length ? matches.map(g => card(g, matches.length === 1)) :
      [h('p', {class:'empty'}, '조건에 맞는 현장 기록이 없습니다.')]));
    focusTicket = null;
  }
  if (!ordered.length) {
    body.replaceChildren(h('p', {class:'empty'}, '이 휴대폰에 보관된 현장 기록이 없습니다.'), addIntake, dispatch);
    return;
  }
  const days = [...new Set(ordered.map(g => g.work_date))];
  const crews = [...new Set(ordered.map(recordGroupName))].sort((a, b) => a.localeCompare(b, 'ko'));
  const form = h('div', {class:'record-filters'}, selector('작업일', 'day', '전체 날짜', days),
    selector('수거팀', 'crew', '전체 팀', crews));
  if (ordered.some(g => !g.closed && workDrafts(g).length)) {
    const drafts = h('input', {type:'checkbox', checked:filters.draftsOnly});
    drafts.addEventListener('change', () => { filters.draftsOnly = drafts.checked; showGroups(); });
    form.append(h('label', {class:'record-draft-filter'}, drafts, '작성 중인 기록만'));
  } else filters.draftsOnly = false;
  body.replaceChildren(...(ordered.length > 1 ? [form, count] : []), results, addIntake, dispatch);
  showGroups();
}
