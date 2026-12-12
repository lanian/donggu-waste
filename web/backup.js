// 단독 모드 백업 파일: 백업 비밀번호(PBKDF2-SHA256 60만 회)로 만든 키로 AES-256-GCM 암호화.
// 형식: 'DGB1'(4) | salt(16) | iv(12) | 암호문+태그   평문 = deflate-raw(JSON)
import { deflateRaw, inflateRaw, concat } from './proto.js';
import { guestListExpiry, LOCAL_INTAKE_PREFIX, validateGuestList } from './guest-list.js';
import { updateWorkDraft, workDrafts } from './guest-work.js';

const subtle = globalThis.crypto.subtle;
const MAGIC = new TextEncoder().encode('DGB1');
const ITER = 600000;

async function keyFrom(password, salt) {
  const base = await subtle.importKey('raw', new TextEncoder().encode(password), 'PBKDF2', false, ['deriveKey']);
  return subtle.deriveKey({ name: 'PBKDF2', hash: 'SHA-256', salt, iterations: ITER }, base, { name: 'AES-GCM', length: 256 }, false, ['encrypt', 'decrypt']);
}

export async function makeBackup(obj, password) {
  const salt = crypto.getRandomValues(new Uint8Array(16)), iv = crypto.getRandomValues(new Uint8Array(12));
  const plain = await deflateRaw(new TextEncoder().encode(JSON.stringify(obj)));
  const ct = new Uint8Array(await subtle.encrypt({ name: 'AES-GCM', iv, additionalData: MAGIC }, await keyFrom(password, salt), plain));
  return concat(MAGIC, salt, iv, ct);
}

export async function openBackup(bytes, password) {
  if (bytes.length < 48 || !MAGIC.every((b, i) => bytes[i] === b)) throw Object.assign(new Error('백업 파일이 아닙니다'), { code: 'NOT_BACKUP' });
  const salt = bytes.slice(4, 20), iv = bytes.slice(20, 32), ct = bytes.slice(32);
  let plain;
  try { plain = new Uint8Array(await subtle.decrypt({ name: 'AES-GCM', iv, additionalData: MAGIC }, await keyFrom(password, salt), ct)); }
  catch { throw Object.assign(new Error('비밀번호가 틀렸거나 파일이 손상되었습니다'), { code: 'BAD_BACKUP_PASSWORD' }); }
  const obj = JSON.parse(new TextDecoder().decode(await inflateRaw(plain)));
  if (obj.format !== 'dg.backup/1') throw Object.assign(new Error('지원하지 않는 백업 형식'), { code: 'NOT_BACKUP' });
  return obj;
}

export const b64 = (u8) => { let s = ''; for (let i = 0; i < u8.length; i += 0x8000) s += String.fromCharCode(...u8.subarray(i, i + 0x8000)); return btoa(s); };
export const unb64 = (s) => Uint8Array.from(atob(s), (c) => c.charCodeAt(0));

// 현장 파일 재전송·PC 확인에는 사진까지 포함한 원래 기록과 발급별 열쇠가 필요하다.
// 이 묶음은 DGB1 암호문 안에만 두고, 만료한 배차의 주민 정보는 되살리지 않는다.
export function guestSnapshot(journal, list, today) {
  if (!Array.isArray(journal)) throw new Error('현장 기록을 읽지 못했습니다.');
  const seen = new Set();
  for (const g of journal) {
    const invalid = () => { throw new Error('현장 기록 형식을 확인하세요.'); };
    if (!g || typeof g.ticket !== 'string' || !g.ticket || seen.has(g.ticket) ||
        !/^\d{4}-\d{2}-\d{2}$/.test(g.work_date) || !Array.isArray(g.entries) ||
        !Number.isInteger(g.exported) || g.exported < 0 || g.exported > g.entries.length) invalid();
    seen.add(g.ticket);
    if (g.local_intake ? g.ticket !== LOCAL_INTAKE_PREFIX + g.work_date :
      g.ticket.startsWith(LOCAL_INTAKE_PREFIX) || !g.crew || (!g.closed && !g.return_key)) invalid();
    const validKind = row => row?.id && (row.kind === 'intake' || (!g.local_intake && ['collection','unload'].includes(row.kind)));
    if (!g.entries.every(validKind) || new Set(g.entries.map(row => row.id)).size !== g.entries.length ||
        !workDrafts(g).every(d => validKind(d) && d.values)) invalid();
  }
  return {
    list: list && guestListExpiry(list) >= today ? validateGuestList(list) : null,
    journal:journal.filter(g => g.work_date >= today || (!g.closed && (g.entries.length || workDrafts(g).length || g.delivery))),
  };
}

export function guestTotals({journal}) {
  let entries = 0, drafts = 0, pictures = 0;
  for (const g of journal) {
    entries += g.entries.length;
    drafts += workDrafts(g).length;
    for (const row of g.entries) pictures += row.photos?.length || 0;
    for (const d of workDrafts(g)) pictures += d.values.photos?.length || 0;
  }
  return `현장 기록 ${entries}건 · 초안 ${drafts}건 · 현장 사진 ${pictures}장`;
}

function combineWork(current, incoming) {
  const same = (a,b) => JSON.stringify(a) === JSON.stringify(b);
  if (same(current, incoming)) return current;
  const conflict = () => { throw new Error('같은 날짜·팀에 서로 다른 현장 기록이 있어 복원하지 않았습니다. 현재 자료와 백업을 각각 보관하세요.'); };
  // 이미 전달·정리한 범위는 절대 재배열하거나 되돌리지 않는다.
  if (current.work_date !== incoming.work_date || current.return_key !== incoming.return_key ||
      current.delivery || incoming.delivery || current.closed || incoming.closed ||
      current.archivedCount !== incoming.archivedCount || current.localCleanedCount !== incoming.localCleanedCount ||
      incoming.exported > current.exported || incoming.acknowledged?.some(id => !current.acknowledged?.includes(id))) conflict();
  const result = structuredClone(current);
  const byId = new Map(current.entries.map(row => [row.id,row]));
  const visits = new Set(current.entries.filter(row => row.kind === 'collection').map(row => row.seq));
  for (const [index,row] of incoming.entries.entries()) {
    if (index < incoming.exported && current.entries[index].id !== row.id) conflict();
    const found = byId.get(row.id);
    if (found) {
      if (!same(found,row)) conflict();
      continue;
    }
    if (workDrafts(current).some(d => d.id === row.id) || (row.kind === 'collection' && visits.has(row.seq))) conflict();
    result.entries.push(row);
  }
  for (const draft of workDrafts(incoming)) {
    const found = workDrafts(result).find(d => d.id === draft.id);
    if (found && !same(found,draft)) conflict();
    if (!found) {
      if (byId.has(draft.id) && !incoming.entries.some(row => row.id === draft.id)) conflict();
      try { updateWorkDraft(result, draft); } catch { conflict(); }
    }
  }
  if (!same(current,result)) result.revision = Math.max(current.revision || 0, incoming.revision || 0) + 1;
  return result;
}

export function mergeGuest(current, incoming) {
  const groups = new Map(current.journal.map(g => [g.ticket,g]));
  for (const other of incoming.journal) {
    const group = groups.get(other.ticket);
    groups.set(other.ticket, group ? combineWork(group,other) : other);
  }
  return {guestList:current.list || incoming.list, guestWorkJournal:[...groups.values()]};
}
