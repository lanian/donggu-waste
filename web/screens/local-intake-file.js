import { makeBackup } from '../backup.js';
import { btn, h, handoff, msgBox, say, toast } from '../core.js';
import { editingInRange, intakeEntry, workDrafts, workFileRanges } from '../guest-work.js';

// 지난 파일의 경계를 유지해야 나중에 접수를 추가해도 같은 건만 다시 보낼 수 있다.
function fileRanges(group) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(group.work_date)) throw new Error('현장 접수의 날짜를 확인하세요.');
  const ranges = [], frozen = group.exported || 0, count = group.entries.length;
  let start = 0;
  function addThrough(end) {
    if (!Number.isInteger(end) || end <= start || end > count) return;
    for (const [from, to] of workFileRanges(group.entries.slice(start, end))) {
      ranges.push([start + from, start + to]);
    }
    start = end;
  }
  for (const end of group.intakeFileEnds || []) if (end <= frozen) addThrough(end);
  addThrough(frozen);
  if (group.delivery?.from === frozen) addThrough(group.delivery.end);
  addThrough(count);
  return ranges;
}

function intakeForFile(entry) {
  if (entry.kind !== 'intake' || typeof entry.received_at !== 'string' ||
      !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z$/.test(entry.received_at)) {
    throw new Error('현장 접수의 종류와 접수 시각을 확인하세요.');
  }
  // 일지·초안·배차의 부가 필드는 내보내지 않는다. 품목도 접수 계약에 있는 값만 사용한다.
  return {...intakeEntry(entry.id, entry), received_at:entry.received_at};
}

function cleanableEntries(group, from, end) {
  if (!group.local_intake || group.delivery || end > group.exported) return [];
  const drafts = new Set(workDrafts(group).map(draft => draft.id));
  return group.entries.slice(from, end).filter(entry => entry.kind === 'intake' && !drafts.has(entry.id));
}

function rangeLabel([from, end]) {
  return from + 1 === end ? end + '번째 접수' : (from + 1) + '–' + end + '번째 접수';
}

export function localIntakeFileActions({group, update, active, finish, confirm}) {
  const panel = h('div', {class:'local-intake-file'});
  if (!group.local_intake || !group.entries.length) return panel;
  const msg = msgBox(), frozen = group.exported || 0;
  const visible = () => active() && panel.isConnected;
  let ranges;
  try { ranges = fileRanges(group); }
  catch (e) { panel.append(say(msg, e.message, true)); return panel; }
  const options = ranges.map((range, i) => {
    const [from, end] = range;
    const label = end <= frozen ? '다시 저장' : from === frozen ? '새 파일' : '앞 파일 저장 후';
    return h('option', {value:i, disabled:from > frozen}, label + ' · ' + rangeLabel(range));
  });
  const selection = h('select', {class:'search'}, ...options);
  const next = ranges.findIndex(([from]) => from === frozen);
  selection.selectedIndex = next >= 0 ? next : ranges.length - 1;
  const password = h('input', {type:'password', autocomplete:'new-password', placeholder:'12자 이상', class:'search'});
  const again = h('input', {type:'password', autocomplete:'new-password', placeholder:'같은 비밀번호 다시 입력', class:'search'});
  const label = (title, input) => h('label', {class:'fld'}, h('span', {}, title), input);
  const save = btn('현장 접수 파일 저장', deliver, 'primary big');
  const notice = h('p',{class:'small',role:'status'});
  function refresh() {
    const [from, end] = ranges[selection.selectedIndex];
    save.disabled = editingInRange(group, from, end);
    notice.hidden = !save.disabled;
    notice.textContent = save.disabled ? '수정 중인 기록이 있습니다. 현장 기록에서 수정을 저장하거나 초안을 버린 뒤 파일을 만드세요.' : '';
  }
  selection.addEventListener('change', refresh);
  refresh();

  async function deliver() {
    if (!visible() || save.disabled) return;
    if ([...password.value].length < 12 || new TextEncoder().encode(password.value).length > 512) {
      say(msg, '파일 비밀번호는 12자 이상, UTF-8 기준 512바이트 이내로 입력하세요.', true);
      password.focus(); return;
    }
    if (password.value !== again.value) {
      say(msg, '두 비밀번호가 일치하지 않습니다. 다시 입력하세요.', true);
      again.focus(); return;
    }
    const [from, end] = ranges[selection.selectedIndex];
    const rows = group.entries.slice(from, end), snapshot = JSON.stringify(rows);
    const attempt = crypto.randomUUID();
    let reserved = false, downloaded = false, failed = '';
    save.disabled = selection.disabled = true;
    try {
      const payload = {format:'dg.field-intake/1', work_date:group.work_date, entries:rows.map(intakeForFile)};
      const encrypted = makeBackup(payload, password.value);
      password.value = ''; again.value = '';
      say(msg, '현장 접수 파일을 암호화하는 중입니다.');
      const bytes = await encrypted;
      if (!visible()) return;
      await update(group.ticket, target => {
        if (!visible()) return false;
        if (!target.local_intake || target.work_date !== group.work_date ||
            (target.exported < end && target.exported !== from) ||
            JSON.stringify(target.entries.slice(from, end)) !== snapshot) {
          throw new Error('접수가 바뀌었습니다. 현장 기록을 다시 열어 주세요.');
        }
        if (target.exported >= end) return false;
        const reservation = target.delivery || {from, end, attempts:[]};
        if (reservation.from !== from || reservation.end !== end) {
          throw new Error('먼저 저장 중이던 현장 접수 파일을 다시 저장하세요.');
        }
        reservation.attempts.push(attempt);
        target.delivery = reservation;
        reserved = true;
      }, 'prepare');
      if (!visible()) return;
      const afterCleanup = Number.isSafeInteger(group.localCleanedCount) && group.localCleanedCount > 0 ?
        '_' + group.localCleanedCount + '건정리후' : '';
      const name = '현장접수_' + group.work_date + afterCleanup + '_' + (from + 1) + '-' + end + '.dgintake';
      const url = URL.createObjectURL(new Blob([bytes], {type:'application/octet-stream'}));
      const link = h('a', {href:url, download:name});
      try {
        document.body.append(link); handoff(); link.click(); downloaded = true;
      } finally {
        link.remove(); setTimeout(() => URL.revokeObjectURL(url), 30000);
      }
    } catch (e) {
      failed = e.message;
    } finally {
      try {
        if (reserved) await update(group.ticket, target => {
          const reservation = target.delivery;
          if (!reservation?.attempts.includes(attempt)) return false;
          if (downloaded) {
            const ends = target.intakeFileEnds || [];
            if (from > 0 && !ends.includes(from)) ends.push(from);
            ends.push(end);
            target.intakeFileEnds = ends;
            target.exported = end;
            delete target.delivery;
          } else {
            reservation.attempts = reservation.attempts.filter(id => id !== attempt);
            if (!reservation.attempts.length) delete target.delivery;
          }
        }, 'settle');
        if (visible()) {
          if (downloaded) { toast('현장 접수 파일을 PC로 옮겨 반영하세요.'); finish(); }
          else if (failed) say(msg, failed, true);
        }
      } catch (e) {
        if (visible()) say(msg, '파일 생성 상태를 저장하지 못했습니다. 같은 파일을 다시 저장하세요. ' + e.message, true);
      } finally { selection.disabled = false; refresh(); }
    }
  }

  panel.append(h('p', {class:'small'}, '파일을 열 비밀번호를 따로 정하세요. 업무 PC에서 [결과 가져오기 → 배차 없는 현장 접수 가져오기]를 열어 반영합니다.'),
    ...(ranges.length > 1 ? [label('파일에 담을 접수', selection)] : []),
    notice, label('파일 비밀번호', password), label('파일 비밀번호 확인', again), save);
  if (group.delivery) panel.append(h('p', {class:'small'}, '지난 파일의 저장이 끝나지 않았습니다. 같은 범위를 다시 저장하세요.'));

  const removableRanges = ranges.filter(([from, end]) => cleanableEntries(group, from, end).length);
  if (removableRanges.length) {
    const choice = h('select', {class:'search'}, ...removableRanges.map((range, i) => h('option', {value:i}, rangeLabel(range))));
    if (removableRanges.length > 1) panel.append(label('PC에서 반영한 파일', choice));
    const clean = btn('PC 반영한 접수 정리', async () => {
      if (!visible() || clean.disabled) return;
      clean.disabled = true;
      try {
        const [from, end] = removableRanges[choice.selectedIndex];
        const selected = cleanableEntries(group, from, end), ids = new Set(selected.map(entry => entry.id));
        const detail = group.work_date + ' ' + rangeLabel([from, end]) + ' 중 ' + ids.size + '건을 이 휴대폰에서 지웁니다. ' +
          '해당 접수가 모두 PC에 반영되었는지 확인하세요. 작성 중인 초안과 다른 접수는 보관합니다.';
        if (!await confirm('PC에 반영한 현장 접수를 정리할까요?', detail, '반영 확인 후 정리', 'danger') || !visible()) return;
        await update(group.ticket, target => {
          if (!visible()) return false;
          if (JSON.stringify(cleanableEntries(target, from, end)) !== JSON.stringify(selected)) {
            throw new Error('정리할 접수가 바뀌었습니다. 현장 기록에서 다시 확인하세요.');
          }
          // 삭제되는 행 앞뒤의 파일 경계와, 이미 파일에 담긴 상태를 함께 옮긴다.
          const boundaries = [], kept = [];
          for (const [first, last] of fileRanges(target)) {
            const rows = target.entries.slice(first, last);
            const keep = first === from && last === end ? rows.filter(row => !ids.has(row.id)) : rows;
            kept.push(...keep);
            if (keep.length && last <= target.exported) boundaries.push(kept.length);
          }
          if (kept.length !== target.entries.length - ids.size) throw new Error('정리할 파일 범위를 다시 확인하세요.');
          target.entries = kept;
          target.intakeFileEnds = boundaries;
          target.exported -= ids.size;
          target.localCleanedCount = (target.localCleanedCount || 0) + ids.size;
        });
        if (visible()) finish();
      } catch (e) { if (visible()) say(msg, e.message, true); }
      finally { clean.disabled = false; }
    }, 'ghost big');
    panel.append(clean);
  }
  panel.append(msg);
  return panel;
}
