// 업무 QR을 받은 휴대폰이 담당 PC에 보낼 수거 기록.
export function workDrafts(group) {
  return [group?.draft, group?.intakeDraft, group?.intakeEdit].filter(Boolean);
}

// 이전 버전에서는 신규 접수와 수정 초안이 같은 칸에 들어 있다. 원본 ID로 구분한다.
function slot(group, draft) {
  if (draft.kind !== 'intake') return 'visit';
  return group.entries?.some(row => row.id === draft.id) ? 'intakeEdit' : 'intake';
}

export function draftForKind(group, kind) {
  const target = kind === 'intake' || kind === 'intakeEdit' ? kind : 'visit';
  return workDrafts(group).find(draft => slot(group, draft) === target);
}

// 파일에 한 번도 담지 않은 원본에 한해 수정 초안이 있으면 전송 전에 저장을 요구한다.
export function editingInRange(group, from, end) {
  if (group.delivery) return false; // 중단된 파일은 처음 예약한 내용으로 전달을 마친다.
  const ids = new Set(workDrafts(group).map(d => d.id));
  return group.entries.slice(Math.max(from, group.exported || 0), end).some(row => ids.has(row.id));
}

// 단일 초안은 이전 형식을 유지하고 세 종류가 동시에 작성돼도 나머지 초안을 보존한다.
export function updateWorkDraft(group, draft, {remove = false} = {}) {
  const current = draftForKind(group, slot(group, draft));
  if (current && current.id !== draft.id) throw new Error('다른 기록을 입력 중입니다. 배차 화면을 다시 여세요.');
  const remaining = workDrafts(group).filter(item => item.id !== draft.id);
  if (!remove) remaining.push(draft);
  const intake = remaining.find(item => slot(group, item) === 'intake');
  const edit = remaining.find(item => slot(group, item) === 'intakeEdit');
  const visit = remaining.find(item => item.kind !== 'intake');
  group.draft = visit || intake || edit || null;
  if (visit && intake) group.intakeDraft = intake;
  else delete group.intakeDraft;
  if (edit && group.draft !== edit) group.intakeEdit = edit;
  else delete group.intakeEdit;
}

function number(value, label, max = 9999, min = 0) {
  if (!/^\d+$/.test(String(value)) || Number(value) < min || Number(value) > max)
    throw new Error(label + '에 ' + min + '~' + max + ' 사이의 정수를 입력하세요.');
  return Number(value);
}
function text(value, label, limit, required = true) {
  const trimmed = String(value ?? '').trim();
  if ((required && !trimmed) || trimmed.length > limit) throw new Error(label + '을(를) ' + limit + '자 이내로 입력하세요.');
  return trimmed;
}
function workItems(rows, additions) {
  if ((!additions && !rows.length) || rows.length > 100) throw new Error('품목은 한 기록에 100개까지 입력할 수 있습니다.');
  return rows.map((row) => {
    const name = text(row.name, '품목명', 60), qty = number(row.qty, '품목 수량', 9999, 1);
    const item = {name, qty};
    if (row.fee_rate_id != null || row.fee_version_id != null) {
      item.fee_rate_id = text(row.fee_rate_id, '공식 품목 번호', 80);
      item.fee_version_id = text(row.fee_version_id, '요금표 버전', 80);
    }
    if (additions) item.collected = number(row.collected, '추가 품목 수거 수량', qty);
    return item;
  });
}
export function collectionNeedsReason(stop, confirmed, qty, additions) {
  return additions.length > 0 || qty.every(n => Number(n) === 0) ||
    stop.items.some((it,i) => it.qty !== Number(confirmed[i]) || Number(qty[i]) !== Number(confirmed[i]));
}
export function collectEntry(id, stop, form) {
  if (form.confirmed.length !== stop.items.length || form.qty.length !== stop.items.length)
    throw new Error('배차 품목을 다시 확인하세요.');
  const confirmed = form.confirmed.map((n) => number(n, '현장 확인 수량'));
  const qty = form.qty.map((n,i) => number(n, '수거 수량', confirmed[i]));
  const additions = workItems(form.additions, true);
  const reasonNeeded = collectionNeedsReason(stop, confirmed, qty, additions);
  if (reasonNeeded && !String(form.reason ?? '').trim())
    throw Object.assign(new Error('변동·미수거 사유를 입력하세요.'), {field:'reason'});
  const reason = text(form.reason, '변동·미수거 사유', 200, reasonNeeded);
  const entry = {id, kind:'collection', seq:stop.seq, qty, confirmed, additions, reason};
  if (form.photos?.length) entry.photos = form.photos;
  return entry;
}
export function intakeEntry(id, form) {
  const phone = form.phone.trim().replace(/[- ()]/g, '');
  if (!/^0[0-9]{8,10}$/.test(phone)) throw new Error('연락처에 지역번호 또는 010을 포함한 전화번호를 입력하세요.');
  return {id, kind:'intake', name:text(form.name,'신청인',60), phone, address:text(form.address,'배출 주소',300),
    dong:text(form.dong,'행정동',20,false), items:workItems(form.items,false)};
}
export function unloadEntry(id, form) {
  const site = text(form.site, '하차지', 120), kg = Number(form.weight_kg);
  if (!Number.isFinite(kg) || kg <= 0 || kg > 1000000) throw new Error('하차 중량은 0보다 크고 1,000,000kg 이하여야 합니다.');
  return {id, kind:'unload', site, weight_kg:kg};
}
export function outcome(entry) {
  const got = entry.qty.reduce((s,n) => s+n, 0) + entry.additions.reduce((s,it) => s+it.collected, 0);
  if (!got) return '미수거';
  return entry.qty.every((n,i) => n === entry.confirmed[i]) && entry.additions.every(it => it.qty === it.collected) ? '수거 완료' : '부분 수거';
}
function encode(bytes) {
  let str = '';
  for (let i = 0; i < bytes.length; i += 0x4000) str += String.fromCharCode(...bytes.subarray(i, i + 0x4000));
  return btoa(str).replaceAll('+','-').replaceAll('/','_').replace(/=+$/, '');
}
// PC의 base64url 암호문 한도(2 MiB) 안에서 한글의 실제 UTF-8 길이까지 센다.
const PLAIN_LIMIT = 1024 * 1024;
export function workFileRanges(entries) {
  const result = [], encoder = new TextEncoder();
  const overhead = encoder.encode('{"entries":[]}').length;
  let start = 0, total = overhead;
  for (let i=0; i<entries.length; i++) {
    const size = encoder.encode(JSON.stringify(entries[i])).length;
    if (size + overhead > PLAIN_LIMIT) throw new Error('한 기록이 결과 파일 크기 한도를 넘었습니다.');
    if (i-start >= 500 || total + size + 1 > PLAIN_LIMIT) {
      result.push([start,i]); start = i; total = overhead;
    }
    total += size + (i===start ? 0 : 1);
  }
  if (start < entries.length) result.push([start,entries.length]);
  return result;
}
export async function createWorkFile({ticket, return_key, entries}) {
  if (!entries.length || entries.length > 500) throw new Error('결과 파일당 1~500건의 기록이 필요합니다.');
  const raw = Uint8Array.from(atob(return_key.replaceAll('-','+').replaceAll('_','/')), c => c.charCodeAt(0));
  const key = await crypto.subtle.importKey('raw', raw, 'AES-GCM', false, ['encrypt']);
  raw.fill(0);
  const iv = crypto.getRandomValues(new Uint8Array(12)), enc = new TextEncoder();
  const plain = enc.encode(JSON.stringify({entries}));
  if (plain.length > PLAIN_LIMIT) throw new Error('결과 파일 크기 한도를 넘었습니다.');
  const cipher = await crypto.subtle.encrypt({name:'AES-GCM', iv, additionalData:enc.encode(ticket)}, key, plain);
  return {schema:'dg.guest-return/1', ticket, iv:encode(iv), ciphertext:encode(new Uint8Array(cipher))};
}
