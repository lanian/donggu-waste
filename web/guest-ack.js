import { concat, eq, importEcdsaPub, sha256, toHex } from './proto.js';
import { workDrafts } from './guest-work.js';

const enc = new TextEncoder(), magic = enc.encode('DGACKKEY');
const invalid = () => new Error('이 배차에서 보낸 기록과 일치하는 PC 반영 확인 QR을 읽어 주세요.');
function bytes(value) {
  if (!/^[A-Za-z0-9_-]+$/.test(value)) throw invalid();
  return Uint8Array.from(atob(value.replaceAll('-','+').replaceAll('_','/')), c => c.charCodeAt(0));
}
function entrySlice(group, first, count) {
  const from = group.entries.findIndex(entry => entry.id === first);
  if (from < 0 || from + count > Math.min(group.exported, group.entries.length)) throw invalid();
  return group.entries.slice(from, from + count);
}

// PC는 전달된 UTF-8 원문을 확인한다. 값·순서 또는 배차가 다르면 같은 개수라도 확인되지 않는다.
export async function verifyWorkAck(group, text) {
  const match = /^DGACK1:([0-9a-f-]{36}):([1-9]\d{0,2}):([A-Za-z0-9_-]{86})(?::([A-Za-z0-9_-]{87}):([A-Za-z0-9_-]{43}))?$/.exec(String(text).trim());
  if (!match || +match[2] > 500) throw invalid();
  const entries = entrySlice(group, match[1], +match[2]);
  const snapshot = JSON.stringify({entries}), ticket = bytes(group.ticket);
  const message = concat(enc.encode('dg.guest-work-applied/1\0'), enc.encode(group.ticket), Uint8Array.of(0),
    await sha256(enc.encode(snapshot)));
  const signature = bytes(match[3]);
  const pinned = eq(ticket.slice(0, magic.length), magic);
  if (pinned === !!match[4]) throw invalid();
  const publicKey = pinned ? ticket.slice(magic.length, magic.length + 65) : bytes(match[4]);
  let fingerprint = null;
  if (!pinned) {
    const key = await crypto.subtle.importKey('raw', bytes(group.return_key), {name:'HMAC',hash:'SHA-256'}, false, ['verify']);
    if (!await crypto.subtle.verify('HMAC',key,bytes(match[5]),concat(message,publicKey,signature))) throw invalid();
    fingerprint = toHex((await sha256(publicKey)).slice(0,6)).toUpperCase().match(/.{4}/g).join('-');
    if (group.ack_pc && group.ack_pc !== fingerprint) throw invalid();
  }
  const key = await importEcdsaPub(publicKey);
  if (!await crypto.subtle.verify({name:'ECDSA',hash:'SHA-256'}, key, signature, message)) throw invalid();
  return {ticket:group.ticket, ids:entries.map(e => e.id), snapshot, fingerprint};
}

export function markAcknowledged(group, proof) {
  if (group.ticket !== proof.ticket || group.delivery || group.closed ||
      (group.ack_pc && group.ack_pc !== proof.fingerprint)) throw invalid();
  const entries = entrySlice(group, proof.ids[0], proof.ids.length);
  if (JSON.stringify({entries}) !== proof.snapshot) throw invalid();
  if (proof.fingerprint) group.ack_pc = proof.fingerprint;
  group.acknowledged = [...new Set([...(group.acknowledged || []), ...proof.ids])];
}

export function removableWorkIds(group) {
  if (group.closed || group.delivery) return [];
  const acknowledged = new Set(group.acknowledged);
  const drafts = workDrafts(group);
  return group.entries.slice(0, group.exported).filter(entry => acknowledged.has(entry.id) &&
    !drafts.some(draft => entry.id === draft.id ||
      (entry.kind === 'collection' && draft.kind === 'collection' && entry.seq === draft.seq))
  ).map(entry => entry.id);
}

export function removeAcknowledged(group, ids) {
  const allowed = new Set(removableWorkIds(group)), selected = new Set(ids);
  if (!selected.size || [...selected].some(id => !allowed.has(id)))
    throw new Error('정리할 기록이 바뀌었습니다. 다시 확인하세요.');
  const visited = new Set(group.archivedStops);
  for (const entry of group.entries) {
    if (selected.has(entry.id) && entry.kind === 'collection') visited.add(entry.seq);
  }
  group.archivedStops = [...visited];
  group.archivedCount = (group.archivedCount || 0) + selected.size;
  group.entries = group.entries.filter(entry => !selected.has(entry.id));
  group.acknowledged = group.acknowledged.filter(id => !selected.has(id));
  // 내보낸 위치 앞쪽에서만 삭제하므로 남은 잠긴 기록과 수정 가능한 기록의 순서는 그대로다.
  group.exported -= selected.size;
}
