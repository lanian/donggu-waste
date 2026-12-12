// 조회용 QR은 발급마다 생성한 열쇠와 암호화한 배차만 운반한다.
import { concat, eq, parseFrame, toHex } from './proto.js';

const CLEAR_LIMIT = 1024 * 1024;
const MAX_FRAMES = 256;
const MAX_BODY = 700;
const FRAME_PREFIX = 'DGV1.';
const KEY_PREFIX = 'DGVIEW1:';
export const LOCAL_INTAKE_PREFIX = 'local-intake:';
const keyPattern = /^DGVIEW1:([0-9a-f]{32}):([A-Za-z0-9_-]{42}[AEIMQUYcgkosw048])$/;

const positive = (n) => Number.isSafeInteger(n) && n > 0;
const text = (s) => typeof s === 'string';
const named = (s) => text(s) && s.trim().length > 0;
function fields(obj, names) {
  return !!obj && typeof obj === 'object' && !Array.isArray(obj) &&
    Object.keys(obj).length === names.length && names.every((n) => Object.hasOwn(obj, n));
}
function realDate(s) {
  if (!text(s) || !/^\d{4}-\d{2}-\d{2}$/.test(s)) return false;
  const value = new Date(s + 'T00:00:00Z');
  return Number.isFinite(value.getTime()) && value.toISOString().slice(0, 10) === s;
}
export const isGuestWork = list => ['dg.guest-work/1', 'dg.guest-work/2', 'dg.guest-work/3'].includes(list?.schema);
export const guestListExpiry = list => list.entry_until ?? list.work_date;

// 발급표의 기존 ACK 공개키 뒤, PC가 인증하는 방문 순번·대조값 목록만 읽는다.
// 이전 발급표·형식 불일치는 발급표 자체가 같을 때만 연결한다.
function visitCodes(ticket) {
  const codes = new Map();
  try {
    const raw = atob(ticket.replaceAll('-','+').replaceAll('_','/'));
    const offset = 8 + 65;
    if (!raw.startsWith('DGACKKEY') || !raw.startsWith('DGVISIT1', offset)) return codes;
    const data = Uint8Array.from(raw, c => c.charCodeAt(0));
    const view = new DataView(data.buffer);
    const count = view.getUint32(offset + 8), head = offset + 12;
    if (head + count * 20 + 28 > data.length) return codes;
    for (let i = 0; i < count; ++i) {
      const pos = head + i * 20, seq = view.getUint32(pos);
      if (!seq || codes.has(seq)) return new Map();
      codes.set(seq, raw.slice(pos + 4, pos + 20));
    }
  } catch { return new Map(); }
  return codes;
}

// 기록을 새 발급표로 복사하면 전달 열쇠·PC 반영 확인이 깨진다. 원본 묶음을 그대로 가리킨다.
export function guestVisits(list, groups) {
  const result = new Map();
  if (!isGuestWork(list)) return result;
  const keys = visitCodes(list.ticket);
  for (const group of groups) {
    if (group.local_intake || group.work_date !== list.work_date) continue;
    const own = group.ticket === list.ticket;
    if (!own && !keys.size) continue;
    const older = own ? null : visitCodes(group.ticket);
    const use = (seq, record = {}) => {
      const existing = result.get(seq);
      if (!own && (!keys.has(seq) || keys.get(seq) !== older.get(seq) ||
          existing?.group.ticket === list.ticket || existing?.group.issue_no > group.issue_no)) return;
      if (existing?.group === group && !record.entry && !record.archived) return;
      result.set(seq, {group, ...record});
    };
    // 수거·하차 초안은 항상 draft에 있고, 나머지 칸은 현장 접수 전용이다.
    if (group.draft?.kind === 'collection') use(group.draft.seq);
    group.entries.forEach((entry,index) => {
      if (entry.kind === 'collection') use(entry.seq, {entry,index});
    });
    for (const seq of group.archivedStops || []) use(seq, {archived:true});
  }
  return result;
}

function validRoute(route, stops) {
  if (!Array.isArray(route)) return false;
  let visit = 0, ended = false, final = false;
  for (const node of route) {
    if (!node || ended) return false;
    const terminal = node.kind === 'depot' || node.kind === 'end';
    if (final && !terminal) return false;
    const keys = ['kind', node.kind === 'stop' ? 'seq' : 'label'];
    if (Object.hasOwn(node, 'point')) {
      const p = node.point;
      if (!Array.isArray(p) || p.length !== 2 || !p.every(Number.isFinite) || Math.abs(p[0]) > 90 || Math.abs(p[1]) > 180) return false;
      keys.push('point');
    }
    if (!fields(node, keys)) return false;
    if (node.kind === 'stop') {
      if (!positive(node.seq) || stops[visit++]?.seq !== node.seq) return false;
    } else {
      if ((!terminal && node.kind !== 'mid' && node.kind !== 'final') || !named(node.label) || [...node.label].length > 80) return false;
      final = node.kind === 'final';
      ended = terminal;
    }
  }
  return visit === stops.length;
}

function validNearby(nearby, stops) {
  if (!nearby || typeof nearby !== 'object' || Array.isArray(nearby)) return false;
  const numbers = new Set(stops.map(s => String(s.seq)));
  return Object.entries(nearby).every(([seq, neighbors]) => {
    if (!numbers.has(seq) || !Array.isArray(neighbors) || neighbors.length > 10) return false;
    const seen = new Set();
    return neighbors.every(pair => {
      if (!Array.isArray(pair) || pair.length !== 2) return false;
      const [other, meters] = pair;
      if (!positive(other) || String(other) === seq || !Object.hasOwn(nearby, other) || seen.has(other)
          || !Number.isInteger(meters) || meters < 0 || meters > 500) return false;
      seen.add(other);
      return true;
    });
  });
}

export function validateGuestList(list) {
  const bad = () => { throw new Error('조회용 배차 목록 형식이 맞지 않습니다. PC에서 새 QR을 발급해 주세요.'); };
  const work = isGuestWork(list);
  const withRoute = list?.schema === 'dg.guest-work/3';
  const withDistances = list?.schema === 'dg.guest-work/2' || list?.schema === 'dg.guest-list/2' ||
    (withRoute && Object.hasOwn(list, 'nearby'));
  const names = ['schema', 'work_date', 'crew', 'crew_id', 'assign_ver', 'issue_no', 'stops'];
  if (work) names.push('ticket', 'return_key');
  if (work && Object.hasOwn(list, 'entry_until')) {
    names.push('entry_until');
    if (!realDate(list.entry_until) || Date.parse(list.entry_until) - Date.parse(list.work_date) !== 86_400_000) bad();
  }
  if (withDistances) names.push('nearby');
  if (withRoute) names.push('route');
  if (!fields(list, names) || (work ? (!named(list.ticket) || list.ticket.startsWith(LOCAL_INTAKE_PREFIX) || !text(list.return_key) || !/^[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]$/.test(list.return_key)) :
      !['dg.guest-list/1', 'dg.guest-list/2'].includes(list.schema)) || !realDate(list.work_date) || !named(list.crew) || !named(list.crew_id) ||
      !positive(list.assign_ver) || !positive(list.issue_no) || !Array.isArray(list.stops)) bad();
  let previous = 0;
  for (const stop of list.stops) {
    if (!fields(stop, ['seq', 'dong', 'address', 'items']) || !positive(stop.seq) || stop.seq <= previous ||
        !text(stop.dong) || !text(stop.address) || !Array.isArray(stop.items)) bad();
    previous = stop.seq;
    for (const item of stop.items) {
      if (!fields(item, ['name', 'spec', 'qty', 'unit']) || !named(item.name) || !text(item.spec) || !text(item.unit) || !positive(item.qty)) bad();
    }
  }
  if (withDistances && !validNearby(list.nearby, list.stops)) bad();
  if (withRoute && !validRoute(list.route, list.stops)) bad();
  return list;
}

export function guestUpdate(current, next, today) {
  if (guestListExpiry(next) < today) throw Object.assign(new Error('지난 날짜의 배차입니다. PC에서 최신 목록을 받아 주세요.'), { code: 'GUEST_OLD' });
  if (next.entry_until && today !== next.entry_until)
    throw Object.assign(new Error('전일 수거 결과 QR은 발급일에만 받을 수 있습니다.'), { code: 'GUEST_OLD' });
  if (!current || guestListExpiry(current) < today) return 'save';
  if (current.work_date !== next.work_date || current.crew_id !== next.crew_id) return 'replace';
  if (next.assign_ver < current.assign_ver || next.assign_ver === current.assign_ver && next.issue_no < current.issue_no)
    throw Object.assign(new Error('이전 배차 QR입니다. 휴대폰에 저장한 목록이 더 최신입니다.'), { code: 'GUEST_OLD' });
  if (next.assign_ver === current.assign_ver && next.issue_no === current.issue_no) return 'duplicate';
  return 'save';
}

async function inflateList(bytes) {
  const reader = new Blob([bytes]).stream().pipeThrough(new DecompressionStream('deflate')).getReader();
  const parts = [];
  let size = 0;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      size += value.byteLength;
      if (size > CLEAR_LIMIT) {
        await reader.cancel();
        throw new Error('조회용 목록의 크기 한도를 넘었습니다.');
      }
      parts.push(value);
    }
  } finally { reader.releaseLock(); }
  return validateGuestList(JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(concat(...parts))));
}

export class GuestScan {
  constructor() {
    this.id = '';
    this.key = null;
    this.parts = new Map();
    this.total = 0;
  }
  clear() {
    this.id = '';
    this.key?.fill(0);
    this.key = null;
    this.parts.clear();
    this.total = 0;
  }
  add(value) {
    if (typeof value !== 'string') throw new Error('PC의 조회용 QR을 비춰 주세요.');
    if (value.startsWith(KEY_PREFIX)) {
      const match = keyPattern.exec(value);
      if (!match) throw new Error('조회용 열쇠 QR을 다시 비춰 주세요.');
      const raw = Uint8Array.from(atob(match[2].replace(/-/g, '+').replace(/_/g, '/') + '='), (c) => c.charCodeAt(0));
      if (this.id && (this.id !== match[1] || !eq(raw, this.key)))
        throw new Error('다른 열쇠 QR입니다. 지금 받던 목록을 계속 비추거나 처음부터 읽어 주세요.');
      if (!this.id) { this.id = match[1]; this.key = raw; }
      return { kind: 'key' };
    }
    if (!this.key) throw new Error('PC에 표시된 조회용 열쇠 QR부터 비춰 주세요.');
    if (!value.startsWith(FRAME_PREFIX)) throw new Error('PC의 조회용 목록 QR을 비춰 주세요.');
    if (value.length > FRAME_PREFIX.length + Math.ceil((MAX_BODY + 28) * 1.5)) throw new Error('조각 크기가 한도를 넘었습니다.');
    let f;
    try { f = parseFrame(value.slice(FRAME_PREFIX.length)); }
    catch { throw new Error('조회용 QR을 선명하게 다시 비춰 주세요.'); }
    if (toHex(f.bundleId) !== this.id) throw new Error('다른 목록의 QR입니다. 현재 열쇠에 맞는 목록을 비춰 주세요.');
    if (f.total > MAX_FRAMES || !f.body.length || f.body.length > MAX_BODY) throw new Error('QR 조각 개수나 크기가 한도를 넘었습니다.');
    if ((this.total && this.total !== f.total) || (this.parts.has(f.idx) && !eq(this.parts.get(f.idx), f.body)))
      throw new Error('목록 조각이 일치하지 않습니다. PC에서 발급한 QR을 다시 읽어 주세요.');
    this.total = f.total;
    this.parts.set(f.idx, f.body);
    let missing = 0;
    while (this.parts.has(missing)) missing++;
    return { kind: 'frame', got: this.parts.size, total: this.total, nextNumber: missing < this.total ? missing + 1 : null };
  }
  async open() {
    if (!this.key || !this.total || this.parts.size !== this.total) throw new Error('목록 QR 조각을 모두 읽어 주세요.');
    const cipher = concat(...Array.from({ length: this.total }, (_, i) => this.parts.get(i)));
    const aad = new TextEncoder().encode(KEY_PREFIX + this.id);
    const aes = await crypto.subtle.importKey('raw', this.key, 'AES-GCM', false, ['decrypt']);
    let compressed;
    try {
      compressed = await crypto.subtle.decrypt({ name: 'AES-GCM', iv: cipher.slice(0, 12), additionalData: aad }, aes, cipher.slice(12));
    } catch { throw new Error('목록과 열쇠가 맞지 않습니다. PC에서 두 QR을 다시 읽어 주세요.'); }
    return inflateList(compressed);
  }
}
