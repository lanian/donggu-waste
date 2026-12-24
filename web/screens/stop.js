// 휴대폰 화면: 접수 상세(현장 처리)·도착·문자·길안내·스티커·금액 고지·정정/취소 요청·재방문
import * as F from '../field.js';
import * as L from '../load.js';
import * as M from '../map.js';
import * as NAV from '../nav.js';
import * as S from '../store.js';
import { LABEL } from '../fees.js';
import { applyReduction } from '../fees.js';
import { deriveStop } from '../fees.js';
import { feeExtra, itemLabel } from '../fees.js';
import { needsFeeNotice } from '../fees.js';
import { won } from '../fees.js';
import { finalUnloadState } from '../final-unload.js';
import { addEvent, ask, backBtn, backName, btn, camInput, cancelAsked, changeReqs, clearRetakes, commit, dial, digits, dongOf, errMsg, fieldEditable, findStop, flushPhotos, flushSteps, fmtPhone, go, h, handoff, isSolo, msgBox, nextSeq, onLock, openExternal, pcStops, pcWorkDate, pendingPhotos, photoRetakes, photoUrls, quantityInput, reduceMotion, render, ro, saveFailed, savedToast, saving, say, sheet, smsTemplates, st, stepper, toast, todayKST, ui } from '../core.js';
import { NO_LOC, navBtn, nearbyPanel, sameDisposalAddress, viewPhoto } from '../widgets.js';
import { loadChip, needsResult, nextToVisit, stateBadge, stopState } from './stoplist.js';
import { intermediateUnload } from './unload.js';

const hhmm = (iso) => new Intl.DateTimeFormat('en-GB', { timeZone: 'Asia/Seoul', hour: '2-digit', minute: '2-digit', hour12: false }).format(new Date(iso));
const collectionWrites = new WeakMap();
const settledStateWrites = new WeakSet();
const collectionPending = () => saveFailed || S.hasPendingSecure('state');
const priorQty = (stop, line) => Math.max(0, Number(stop.items.find((item) => item.line_id === line.line_id)?.prior_collected) || 0);
// 아직 결과로 저장하지 않은 '실물 배출표 확인' 표시: 업무 상태 → (접수 ID → 표시한 때의 수량). 화면을 다시 그려도 남기되,
// 그 뒤 수량이 바뀌면 다시 확인해야 하므로 풀고 까닭을 알린다(null = 풀렸음). 저장 뒤에는 결과 기록이 원본이다.
const labelTicks = new WeakMap();
const labelBasis = (d) => JSON.stringify(d.lines.map((l) => [l.line_id, l.qty_confirmed, l.qty_collected]));
const KEEP_OUT = ['FEE_REFUSED', 'NO_STICKER'];
const memoOperations = new WeakMap(), memoRecoveries = new Map();
// 저장에 실패한 메모는 잠금 뒤 다시 시도할 수 있게 이벤트 ID만 남긴다. 원문(text·draft)과 저장 중 작업(promise, 옛 업무 상태를 붙잡음)은
// 잠글 때 버린다: 원문은 이미 대기 암호문 안의 이벤트에 있고, 다시 시도는 그 이벤트 ID로 찾는다.
onLock(() => {
  for (const [eventId] of memoRecoveries) memoRecoveries.set(eventId, { eventId, version: 0, busy: false, failed: true });
});
// 결과 저장 띠: 저장 직후 5초 동안 하단 바 바로 위에 "{N}번 · {결과}로 저장됨 [결과 바꾸기]". 화면을 옮기거나 잠그면 사라진다.
const SAVED_BAND_MS = 5000;
let savedBand = null; // { source, id, route, text, until } — 방문 번호·결과 이름만(개인정보 없음)
onLock(() => { savedBand = null; });
addEventListener('hashchange', () => { savedBand = null; });
// 증거 사진을 찍으러 간 미수거: ui.photoThen = { id, outcome } (접수 ID·결과 이름만, 개인정보 없음). 사진이 저장되면 그 지점 화면에
// "사진 저장됨 — [미수거로 저장]" 한 번으로 마친다. 결과를 저장하거나 다른 지점을 열거나 잠그면 지운다.
onLock(() => { delete ui.photoThen; });

let pcHelpCopy = null;
// 화면/복사 전용: 주민 정보나 전송 동작을 포함하지 않고 PC의 수거 입력을 돕는다.
async function screenPcInputHelp(id) {
  const source = st, entryRoute = location.hash;
  // 수량 버튼에 반영됐지만 debounce에 대기 중인 값도 전달 화면보다 먼저 정착시킨다.
  await flushSteps();
  if (st !== source || location.hash !== entryRoute) return h('main');
  const stop = source && findStop(id);
  const back = () => go('/stop/' + id);
  if (!source || !stop || stop.pii_purged) return h('main', {}, btn('접수 상세로', back, 'ghost'), h('h1', {}, 'PC 입력 도움'), h('p', {}, '이 접수의 입력 도움을 표시할 수 없습니다.'));
  const activeWrite = collectionWrites.get(source)?.get(id), route = location.hash, mode = source.mode;
  const stateWrite = saving, waitingStateWrite = !settledStateWrites.has(stateWrite);
  const busySave = !!activeWrite || waitingStateWrite;
  const referenceKey = () => JSON.stringify({ stop, events: source.events.filter((event) => event.request_id === id) });
  const snapshot = referenceKey();
  const d = deriveStop(stop, source.events);
  const relevant = source.events.filter((e) => e.request_id === stop.request_id && ['ITEM_RESULT', 'ATTEMPT'].includes(e.kind)
    && !(e.seq <= (stop.since_seq || 0)) && (!stop.pc_collection_ver || e.base_req_ver >= stop.pc_collection_ver && e.body?.pc_collection_ver === stop.pc_collection_ver));
  const last = [...relevant].reverse().find((e) => e.kind === 'ATTEMPT');
  const instant = last && new Date(last.ts);
  const day = instant && Number.isFinite(instant.getTime()) ? new Date(instant.getTime() + 9 * 3600000).toISOString().slice(0, 10) : todayKST();
  const recordedDays = relevant.map((event) => {
    const at = new Date(event.ts);
    return Number.isFinite(at.getTime()) ? new Date(at.getTime() + 9 * 3600000).toISOString().slice(0, 10) : null;
  });
  const days = [...new Set(recordedDays.filter(Boolean))].sort(), mixedDays = days.length > 1, unknownDay = recordedDays.includes(null);
  const dateText = mixedDays ? `기록일 ${days[0]} ~ ${days[days.length - 1]} · ${days.length}일` : unknownDay ? '수거일 확인 필요' : `수거일 ${day}`;
  const dateNote = mixedDays ? '여러 날짜의 추가 수거 합계입니다. PC 입력 전 원래 수거 기록에서 일자별 수량을 확인하세요.'
    : unknownDay ? '날짜가 확인되지 않은 기록이 있습니다. 실제 수거일을 확인한 뒤 PC에 입력하세요.' : '';
  const status = busySave ? '저장 중 · 저장 결과를 확인한 뒤 PC에 전달하세요'
    : collectionPending() ? '저장 대기 · 수거 기록을 다시 저장한 뒤 PC에 전달하세요'
    : d.resultNeedsConfirmation ? '결과 재확인 필요 · 수거 결과를 다시 선택해 저장한 뒤 PC에 전달하세요'
    : stop.removed ? '참고용 · 목록에서 제외된 접수입니다. PC 처리 상태를 먼저 확인하세요'
    : stop.status === 'CANCELLED' ? '참고용 · 취소된 접수입니다. PC 처리 상태를 먼저 확인하세요'
    : d.outcome ? LABEL.outcome[d.outcome] : '결과 미확정 · 실제 수거 여부를 확인하세요';
  const reference = busySave || collectionPending() || d.resultNeedsConfirmation || !d.outcome || stop.removed || stop.status === 'CANCELLED' || mixedDays || unknownDay;
  const rows = d.lines.map((line) => {
    const previous = (stop.items.find((i) => i.line_id === line.line_id)?.prior_collected || 0);
    return { ...line, unit_label: line.unit_label || line.unit || '', previous, added: Math.max(0, line.qty_collected - previous) };
  });
  const addedLabel = mixedDays ? '추가 수거 합계 (참고)' : '이번 수거';
  const matching = '품목명·규격·단위로 맞추세요. 휴대폰과 PC의 품목 순번은 다를 수 있습니다.';
  const duplicate = 'PC 기존 수거량을 이전 수거와 대조하세요. 이미 목표 누적과 같으면 다시 입력하지 마세요.';
  const note = [`접수번호 ${stop.receipt_no}`, dateText, mixedDays ? `전체 기록일 ${days.join(' · ')}` : '', status, dateNote,
    ...rows.map((line, i) => `${i + 1}. ${line.name} ${line.spec || ''}${line.kind === 'FIELD' ? ' [현장 추가 · PC 품목 확인]' : ''}: 현장 확인 ${line.qty_confirmed}${line.unit_label} · 이전 수거 ${line.previous}${line.unit_label} · ${addedLabel} ${line.added}${line.unit_label} · 목표 누적 ${line.qty_collected}${line.unit_label} · 남음 ${line.remaining}${line.unit_label}${line.reason ? ` · 사유 ${LABEL.reason[line.reason] || line.reason}` : ''}`),
    matching, duplicate, 'PC에서 실제 수거일과 대조한 수량을 확인한 뒤 저장하세요.'].filter(Boolean).join('\n');
  const fallback = h('textarea', { readonly: true, hidden: true, rows: 6, class: 'search', 'aria-label': 'PC 전달 내용' }, note);
  const message = h('p', { class: 'small', role: 'status' });
  const current = () => st === source && source.mode === mode && body.isConnected && location.hash === route && findStop(id) === stop;
  const canCopy = () => current() && !stop.pii_purged && !collectionPending() && !collectionWrites.get(source)?.has(id)
    && !deriveStop(stop, source.events).resultNeedsConfirmation
    && stateWrite === saving && settledStateWrites.has(saving) && snapshot === referenceKey();
  const refresh = () => { if (current()) render(); };
  const blocked = busySave || collectionPending() || d.resultNeedsConfirmation || !!pcHelpCopy;
  const receiptCopy = btn('접수번호 복사', () => copy(true), 'big', { disabled: blocked });
  const fullCopy = btn('전달 내용 복사', () => copy(false), 'big primary', { disabled: blocked });
  const actions = h('div', { class: 'grid2 pc-help-copy', 'aria-label': 'PC 입력 참고 복사' }, receiptCopy, fullCopy);
  const pendingCopy = pcHelpCopy;
  if (pendingCopy) message.textContent = '앞선 복사 요청을 마치는 중입니다.';
  const syncCopy = () => {
    receiptCopy.disabled = fullCopy.disabled = !!pcHelpCopy || !canCopy();
    if (pcHelpCopy) actions.setAttribute('aria-busy', 'true'); else actions.removeAttribute('aria-busy');
  };
  async function copy(receiptOnly) {
    if (pcHelpCopy) return;
    if (!canCopy()) { refresh(); return; }
    let finish;
    const operation = { done: new Promise((resolve) => { finish = resolve; }) };
    pcHelpCopy = operation; syncCopy(); fallback.hidden = true; message.textContent = '복사 중…';
    const text = receiptOnly ? stop.receipt_no : note;
    try {
      await navigator.clipboard.writeText(text);
      if (canCopy()) message.textContent = receiptOnly ? '접수번호를 복사했습니다.' : '전달 내용을 복사했습니다.'; else refresh();
    } catch {
      if (!canCopy()) { refresh(); return; }
      fallback.value = text; fallback.hidden = false; fallback.focus(); fallback.select();
      message.textContent = '선택된 내용을 길게 눌러 복사하세요.';
    } finally {
      if (pcHelpCopy === operation) pcHelpCopy = null;
      if (current()) syncCopy();
      finish();
    }
  }
  const body = h('section', { class: 'pc-input-help' + (reference ? ' reference' : '') },
    h('div', { class: 'pc-help-identity' }, h('p', { class: 'small' }, 'PC에서 찾을 접수번호'),
      h('strong', { class: 'pc-help-receipt', 'aria-label': 'PC에서 찾을 접수번호' }, stop.receipt_no),
      h('p', { class: 'pc-help-date' }, dateText)),
    h('p', { class: 'pc-help-status small' + (reference ? ' callout warn' : ''), role: 'status' }, status),
    dateNote ? h('p', { class: 'callout info small pc-help-date-note' }, dateNote) : null,
    actions, fallback, message,
    h('p', { class: 'small pc-help-matching' }, matching), h('p', { class: 'small pc-help-duplicate' }, duplicate),
    h('section', { class: 'pc-help-items', 'aria-label': '품목별 수량 대조' },
      ...rows.map((line, i) => h('article', { class: 'card pc-help-item' },
        h('h3', {}, `${i + 1}. ${line.name}`),
        h('p', { class: 'small pc-help-spec' }, `규격 ${line.spec || '미지정'} · 단위 ${line.unit_label}`),
        line.kind === 'FIELD' ? h('p', { class: 'badge field pc-help-field' }, '현장 추가 · PC 품목 확인') : null,
        h('strong', { class: 'pc-help-quantity' + (!line.added ? ' zero' : '') }, `${addedLabel} ${line.added}${line.unit_label}`),
        h('p', { class: 'small pc-help-compare' }, h('span', {}, `현장 확인 ${line.qty_confirmed}${line.unit_label}`), h('span', {}, `이전 수거 ${line.previous}${line.unit_label}`),
          h('span', {}, `목표 누적 ${line.qty_collected}${line.unit_label}`), h('span', {}, `남음 ${line.remaining}${line.unit_label}`)),
        line.reason ? h('p', { class: 'small pc-help-reason' }, `사유 ${LABEL.reason[line.reason] || line.reason}`) : null))));
  if (activeWrite) activeWrite.promise.then(refresh, refresh);
  if (pendingCopy) pendingCopy.done.then(refresh);
  // 스티커/추가 금액처럼 직접 기록을 쓰는 경로도 암호화 저장 응답까지 확인한다.
  if (waitingStateWrite) {
    const settled = () => { settledStateWrites.add(stateWrite); setTimeout(refresh, 0); };
    stateWrite.then(settled, settled);
  }
  return h('main', { class: 'pc-help-page' }, h('header', { class: 'bar' }, btn('접수 상세로', back, 'ghost'), h('h1', { class: 'bar-title' }, 'PC 입력 도움')),
    h('p', { class: 'small pc-help-intro' }, '휴대폰 기준을 보며 PC의 같은 접수에 입력하세요.'), body);
}
function pcInputHelp(stop) {
  ui.pcInputBack = { id: stop.request_id, y: scrollY, source: st, mode: st.mode, stop };
  go('/pc-input/' + stop.request_id);
}
// [도착]: 시각과(허용했으면) 휴대폰 위치·정확도. 위치는 결과 파일로만 PC에 가고 지도 서버로는 보내지 않는다.
async function arrive(stop) {
  const geo = st.geoEvidence !== false ? await M.myFix({ ask: true, timeout: 8000 }) : null;
  await addEvent(stop, 'ARRIVE', geo ? { lat: geo.lat, lon: geo.lon, acc: geo.acc } : {});
  toast(geo ? `도착을 기록했습니다 (위치 오차 약 ${geo.acc}m)` : '도착을 기록했습니다 (위치 없음)');
  render();
}
// [문자]: 문구를 골라 문자 앱을 연다. 기록에는 문구 종류만 남기고 내용은 남기지 않는다.
async function smsSheet(stop, d) {
  const tpls = smsTemplates();
  const v = await sheet({ title: '문자 보내기', text: '문구를 고르면 문자 앱이 열립니다. 보내기 전에 내용을 확인하세요. 이 주민의 접수번호·시각만 들어갑니다.',
    choices: tpls.map((t, i) => ({ label: t.label, value: i, cls: i === 0 ? 'primary' : '' })) });
  if (v == null) return;
  const t = tpls[v];
  await addEvent(stop, 'SMS_INTENT', { template: t.id });
  handoff();
  openExternal(F.smsHref(stop.phone, F.fillSms(t.text, stop, d.appt)));
  render();
}
// 스티커·신고필증 확인 (품목별 3가지). 없음·불일치면 그 품목을 수거할지 바로 정한다.
async function stickerCheck(stop, l, result) {
  const source = st, route = location.hash, mode = source?.mode, id = stop.request_id;
  const owned = () => st === source && st?.mode === mode && S.isUnlocked() && location.hash === route && findStop(id) === stop;
  if (!owned()) return;
  await flushSteps();
  if (!owned() || collectionPending()) return;
  let decision, number = '';
  if (result !== 'OK') {
    const controller = new AbortController();
    const leave = () => controller.abort();
    const observer = new MutationObserver(() => { if (!owned()) leave(); });
    addEventListener('hashchange', leave);
    observer.observe(document.body, { childList: true, subtree: true });
    try {
      const now = deriveStop(stop, source.events), line = now.lines.find((x) => x.line_id === l.line_id) || l;
      const previous = priorQty(stop, line), extra = Math.max(0, line.qty_collected - previous);
      const body = h('div', { class: 'sticker-context' },
        h('p', { class: 'sticker-item' }, h('strong', {}, line.name), line.spec ? ` · ${line.spec}` : ''),
        h('p', {}, `이번 추가 ${extra}${line.unit_label} · 이전 수거 ${previous}${line.unit_label}`),
        h('p', {}, `미수거를 고르면 이번 추가는 0${line.unit_label}로 바꾸고, 이전 수거는 유지합니다.`),
        h('p', { class: 'small' }, '수거 결정만 기록합니다. 실제 실은 수량과 최종 수거 결과는 별도로 확인·저장하세요.'));
      const closed = sheet({ title: `스티커·필증 ${LABEL.sticker[result]}`, body, signal: controller.signal,
        input: result === 'MISMATCH' ? { label: '붙어 있는 번호 (선택)', placeholder: '예: 0011-0042', value: now.stickers[l.line_id]?.number || '',
          validate: (value) => value.length > 30 ? '번호는 30자 이내로 적어 주세요.' : '' } : null,
        choices: [{ label: '그래도 수거', value: 'COLLECT' }, { label: '미수거 (사유 기록)', value: 'LEAVE' }] });
      body.closest('dialog')?.classList.add('sticker-sheet');
      const value = await closed;
      if (value == null || controller.signal.aborted || !owned()) return;
      decision = typeof value === 'object' ? value.value : value;
      number = typeof value === 'object' ? value.text : '';
    } finally {
      observer.disconnect(); removeEventListener('hashchange', leave);
    }
  }
  if (!owned()) return;
  l = deriveStop(stop, source.events).lines.find((line) => line.line_id === l.line_id) || l;
  // 확정한 선택은 저장 중 이동해도 같은 원본 상태에 두 기록을 연속으로 남긴다.
  const check = addEvent(stop, 'STICKER_CHECK', { line_id: l.line_id, result, ...(number ? { number } : {}), ...(decision ? { decision } : {}) });
  const quantity = decision === 'LEAVE' ? addEvent(stop, 'ITEM_RESULT', { line_id: l.line_id, line_kind: l.kind, qty_confirmed: Math.max(priorQty(stop, l), l.qty_confirmed), qty_collected: priorQty(stop, l), reason: 'NO_STICKER' }) : null;
  await Promise.all([check, quantity]);
}
// 현장 금액 변경 고지: 접수 때보다 금액이 늘면 주민 안내 결과를 기록한다. 거부하면 늘어난 품목은 미수거.
// 돌려주는 값: true = 계속 저장, false = 저장 멈춤
async function feeNotice(stop, d) {
  const source = st, route = location.hash;
  const active = () => st === source && location.hash === route && findStop(stop.request_id) === stop;
  const x = feeExtra(d), f = d.fee;
  const v = await sheet({ title: `추가 금액 ${won(x)}`,
    text: `접수 당시 ${won(f.received)} → 현장 확인 ${won(f.confirmedSubtotal)}${f.pendingCount ? ` (금액 확인 대기 ${f.pendingCount}건 제외)` : ''}.`
      + (f.reductionRate ? ` 감면 ${f.reductionRate}% 적용 시 늘어나는 부과 금액은 ${won(applyReduction(x, f.reductionRate, f.reductionRoundUnit).levied)}입니다.` : '') + ' 주민에게 안내하고 결과를 고르세요.',
    choices: [{ label: LABEL.feeResponse.AGREED, value: 'AGREED', cls: 'primary' }, { label: LABEL.feeResponse.NOTIFIED, value: 'NOTIFIED' },
      { label: LABEL.feeResponse.REFUSED, value: 'REFUSED', cls: 'danger' }] });
  if (v == null || !active()) return false;
  const body = { received: f.received, total: f.confirmedSubtotal, extra: x, pending: f.pendingCount, response: v };
  if (v !== 'REFUSED') { await addEvent(stop, 'FEE_NOTICE', body); return true; }
  // 늘어난 부분: 현장 추가 품목 전체, 접수 품목은 접수 수량을 넘는 만큼
  const lines = [];
  for (const l of d.lines) {
    if (!active()) return false;
    if (l.price == null) continue;
    if (l.kind === 'FIELD' && l.qty_confirmed > 0) { lines.push(l.line_id); await addEvent(stop, 'ITEM_RESULT', { line_id: l.line_id, line_kind: l.kind, qty_confirmed: l.qty_confirmed, qty_collected: priorQty(stop, l), reason: 'FEE_REFUSED' }); }
    else if (l.kind === 'RECEIVED' && l.qty_confirmed > l.qty_received) { lines.push(l.line_id); await addEvent(stop, 'ITEM_RESULT', { line_id: l.line_id, line_kind: l.kind, qty_confirmed: l.qty_confirmed, qty_collected: Math.max(priorQty(stop, l), Math.min(l.qty_collected, l.qty_received)), reason: 'FEE_REFUSED' }); }
  }
  if (!active()) return false;
  await addEvent(stop, 'FEE_NOTICE', { ...body, lines });
  if (!active()) return false;
  ui.tried = stop.request_id; ui.outcomeMsg = '추가 금액을 거부한 품목을 미수거로 바꿨습니다. 결과를 다시 골라 주세요 (일부 수거·미수거).';
  render();
  return false;
}
// 수거 전 사진 카메라를 바로 연다(화면 밖 #cam-BEFORE). 누른 동작 안에서 불러야 휴대폰이 카메라를 연다.
function openCamera(stop, phase = 'BEFORE') {
  ui.photoTarget = { stopId: stop.request_id, phase };
  handoff();
  camInput(phase).click();
}
// 부재·미배출로 미수거할 때는 사진 1장 이상, 또는 찍지 못한 이유가 있어야 한다.
// [📷 사진 찍으러 가기]는 카메라를 바로 열고 "미수거로 저장하려던 것"을 기억한다(사진이 저장되면 확인 한 번으로 마침).
async function evidence(stop, d, outcome = 'NOT_COLLECTED') {
  const v = await sheet({ title: '증거 사진이 필요합니다', text: '부재·배출 안 됨으로 미수거하려면 현장 사진을 1장 이상 찍어 주세요. 찍을 수 없으면 이유를 고르세요.',
    choices: [{ label: '📷 사진 찍으러 가기', value: 'PHOTO', cls: 'primary' }, ...Object.entries(LABEL.noPhoto).map(([k, t]) => ({ label: `사진 불가: ${t}`, value: k }))] });
  if (v == null) return null;
  if (v === 'PHOTO') { ui.photoThen = { id: stop.request_id, outcome }; openCamera(stop, 'BEFORE'); return null; }
  return v;
}
// 사유가 빠진 품목이 있을 때: 오류 문구 대신 하단 시트. 품목마다 큰 사유 칩(기존 사유 코드 7개), 두 품목 이상이면 맨 위에
// '모든 품목 같은 사유' 줄. 모든 품목에 사유가 정해져야 [이 사유로 … 저장]이 켜진다. 돌려주는 값: { line_id: 사유 코드 }, 취소·이탈은 null.
async function reasonSheet(stop, outcomeKey, need, preset = '') {
  const source = st, route = location.hash, id = stop.request_id;
  const owned = () => st === source && S.isUnlocked() && location.hash === route && findStop(id) === stop;
  const codes = Object.keys(LABEL.reason).filter(Boolean);
  const picked = Object.fromEntries(need.map((l) => [l.line_id, codes.includes(preset) ? preset : '']));
  const sets = [];
  let save = null;
  const sync = () => {
    for (const { lineIds, buttons } of sets) for (const [code, b] of buttons) {
      const on = lineIds.every((lid) => picked[lid] === code);
      b.classList.toggle('on', on); b.setAttribute('aria-pressed', String(on));
    }
    if (save) save.disabled = need.some((l) => !picked[l.line_id]);
  };
  const chips = (label, lineIds, cls) => {
    const buttons = codes.map((code) => [code, btn(LABEL.reason[code], () => { for (const lid of lineIds) picked[lid] = code; sync(); }, 'opt reason-chip')]);
    sets.push({ lineIds, buttons });
    return h('div', { class: 'reason-chips ' + cls, role: 'group', 'aria-label': label }, ...buttons.map(([, b]) => b));
  };
  const body = h('div', { class: 'reason-sheet-body' },
    need.length > 1 ? h('div', { class: 'reason-block' }, h('p', { class: 'reason-head' }, '모든 품목 같은 사유'),
      chips('모든 품목 같은 사유', need.map((l) => l.line_id), 'reason-all')) : null,
    ...need.map((l) => h('div', { class: 'reason-block reason-item' },
      h('p', { class: 'reason-head' }, h('strong', {}, `${l.name}${l.spec ? ' ' + l.spec : ''}`), ` · 못 실은 ${l.remaining}${l.unit_label || ''}`),
      chips(`${l.name} 사유 고르기`, [l.line_id], 'reason-one'))));
  const controller = new AbortController();
  const leave = () => controller.abort();
  const observer = new MutationObserver(() => { if (!owned()) leave(); });
  addEventListener('hashchange', leave);
  observer.observe(document.body, { childList: true, subtree: true });
  try {
    const name = LABEL.outcome[outcomeKey];
    const closed = sheet({ title: `${stop.seq}번 ${name} 사유`, text: '못 실은 품목마다 사유를 고르세요.', body, signal: controller.signal,
      choices: [{ label: `이 사유로 ${name} 저장`, value: true, cls: 'primary' }] });
    const dialog = body.closest('dialog');
    dialog?.classList.add('reason-sheet');
    save = dialog?.querySelector('.sheet-actions .btn') || null;
    sync();
    // 저장 단추가 꺼져 있으면 첫 칩에 초점(시트는 첫 단추에 초점을 주려 한다)
    setTimeout(() => { if (dialog?.isConnected && save?.disabled) dialog.querySelector('.reason-chip')?.focus(); }, 40);
    const value = await closed;
    return value === true && !controller.signal.aborted && owned() && need.every((l) => picked[l.line_id]) ? { ...picked } : null;
  } finally {
    observer.disconnect(); removeEventListener('hashchange', leave);
  }
}

// 싣기 안내: 품목별 적재 기준표의 취급 표시(2인·세워서·유리 등)와 짐 양(추정)
function loadGuide(items) {
  const l = L.loadOf(items);
  if (!l.tags.length && l.m3 < 1) return null;
  return h('div', { class: 'load-guide' }, h('p', {}, h('strong', {}, '싣기'), ` 약 ${l.m3}m³ · ${l.kg.toLocaleString()}kg (추정)`),
    l.tags.length ? h('ul', {}, ...l.tags.map((t) => h('li', {}, loadChip(t), ' ', L.TAGS[t].hint))) : null);
}
function teamNeighbours(stop, loc) {
  const distances = NAV.hasCoord(loc), rows = [];
  let missing = false;
  const byId = new Map();
  for (const event of st.events) {
    if (!byId.has(event.request_id)) byId.set(event.request_id, []);
    byId.get(event.request_id).push(event);
  }
  for (const other of st.daylist.stops) {
    if (other.request_id === stop.request_id || other.removed || other.pii_purged || other.status === 'CANCELLED') continue;
    const result = deriveStop(other, byId.get(other.request_id) || []);
    if (!needsResult(other, result)) continue;
    if (!distances) {
      if (sameDisposalAddress(stop, other)) rows.push({stop: other, metres: 0});
    } else if (NAV.hasCoord(result.loc)) {
      const metres = NAV.straightMetres(loc, result.loc);
      if (metres <= 500) rows.push({stop: other, metres});
    } else missing = true;
  }
  rows.sort((a, b) => a.metres - b.metres || a.stop.seq - b.stop.seq);
  return {rows: rows.slice(0, 10), distances, missing, address: stop.address};
}

async function screenStop(id) {
  const stop = findStop(id);
  if (!stop) { go('#/home'); return h('main'); }
  const source = st, route = location.hash;
  let view;
  const owned = () => st === source && findStop(id) === stop;
  const current = () => owned() && !!view?.isConnected && location.hash === route;
  if (!collectionWrites.has(source)) collectionWrites.set(source, new Map());
  const writes = collectionWrites.get(source), activeWrite = writes.get(id);
  const pendingSave = collectionPending(), busySave = !!activeWrite;
  const resultUnsaved = pendingSave || busySave;
  const d = deriveStop(stop, st.events);
  const resultConfirmed = !resultUnsaved && !d.resultNeedsConfirmation;
  // 새 목록에서 바뀐 표시는 한 번 열어 보면 지운다
  const seen = (st.listChanges || {})[id];
  if (seen) { delete st.listChanges[id]; commit(); }
  if (ui.photoThen && ui.photoThen.id !== id) delete ui.photoThen;  // 다른 지점을 열면 "사진 찍고 미수거" 기억을 버린다
  const purged = !!stop.pii_purged;
  const setLine = async (l, patch, acceptedQuantity = false) => {
    // 이미 누른 수량은 화면 이동·앞선 저장 실패 뒤의 flush에서도 같은 접수에 보존한다.
    if (!owned() || !acceptedQuantity && (!current() || collectionPending() || writes.has(id))) return;
    // 화면을 그린 뒤 다른 수량이 저장됐을 수 있으니 지금 기록에서 다시 계산한 값 위에 바꾼 칸만 덮는다
    const now = deriveStop(stop, st.events).lines.find((x) => x.line_id === l.line_id) || l;
    const v = { qty_confirmed: now.qty_confirmed, qty_collected: now.qty_collected, reason: now.reason, ...patch };
    v.qty_confirmed = Math.max(priorQty(stop, l), v.qty_confirmed);
    v.qty_collected = Math.max(priorQty(stop, l), v.qty_collected);
    if (v.qty_collected > v.qty_confirmed) v.qty_collected = v.qty_confirmed;
    const write = addEvent(stop, 'ITEM_RESULT', { line_id: l.line_id, line_kind: l.kind, ...v });
    const previous = writes.get(id);
    if (previous?.kind === 'collection') { await write; return; } // 바깥 결과 저장을 교체하거나 자기 자신을 기다리지 않는다.
    const tracked = { kind: 'line' };
    tracked.promise = Promise.all([...(previous ? [previous.promise] : []), write]).finally(() => {
      if (writes.get(id) === tracked) writes.delete(id);
    });
    writes.set(id, tracked); freezeCollection();
    await tracked.promise;
    if (current()) await render();
  };

  const smsLog = st.events.filter((e) => e.request_id === id && e.kind === 'SMS_INTENT');
  const helpButton = !purged ? btn('PC 입력 도움', async () => {
    if (!current() || collectionPending() || writes.has(id)) return;
    await flushSteps();
    if (!owned() || location.hash !== route) return;
    if (collectionPending() || writes.has(id) || deriveStop(stop, source.events).resultNeedsConfirmation) { await render(); return; }
    pcInputHelp(stop);
  }, 'big', { disabled: resultUnsaved || d.resultNeedsConfirmation }) : null;
  const info = h('section', { class: 'card who' },
    seen ? h('p', { class: 'callout info changed-note' }, '새 목록에서 바뀐 곳: ' + seen.map((c) => F.DIFF_LABEL[c] || c).join(', ')) : null,
    purged ? h('p', { class: 'name' }, '개인정보 정리됨') : h('p', { class: 'name' }, stop.name),
    purged ? h('p', { class: 'small' }, '결과 반영이 확인되어 이 휴대폰에서 이름·연락처·주소를 지웠습니다. 수거 기록은 남아 있습니다.')
      : h('p', { class: 'phone' }, h('a', { href: 'tel:' + stop.phone, onclick: async (e) => { e.preventDefault(); await dial(stop); } }, fmtPhone(stop.phone))),
    purged ? null : h('p', { class: 'addr' }, stop.address),
    !purged && !stop.removed && !isSolo() && st.daylist?.stops.includes(stop)
      ? nearbyPanel(() => teamNeighbours(stop, d.loc)) : null,
    dongOf(stop) ? h('p', { class: 'dong-line' }, h('em', { class: 'chip dong' }, dongOf(stop))) : null,
    stop.spot_note ? h('p', { class: 'spot' }, '배출 위치: ' + stop.spot_note) : null,
    stop.memo ? h('p', { class: 'memo' }, '요청: ' + stop.memo) : null,
    h('p', { class: 'small' }, stop.eta ? `${stop.receipt_no} · 도착 예정 ${stop.eta}` : stop.receipt_no),
    stop.pc_collection_ver ? h('p', { class: 'callout info small' }, 'PC에서 직접 입력한 수거량을 반영한 목록입니다. 이전 수거분에서 이어서 계산합니다.') : null,
    stop.levy_no ? h('p', { class: 'small levy-no' }, `부과번호 ${stop.levy_no}`) : null,
    stop.removed ? h('p', { class: 'callout warn' }, '새 목록에서 빠진 건입니다. PC 담당자 확인이 필요합니다.') : null,
    stop.field ? h('p', { class: 'callout info' }, `이 휴대폰에서 받은 ${stop.channel || '현장'} 접수입니다(임시번호 ${stop.receipt_no}${stop.planned_date ? ` · 예정일 ${stop.planned_date}` : ''}). PC 접수번호는 PC 반영 뒤 목록에 나옵니다.`) : null,
    cancelAsked(stop.request_id) ? h('p', { class: 'callout warn' }, '취소를 요청했습니다. PC 담당자가 확인하기 전까지는 원래 접수 그대로입니다.') : null,
    stop.status === 'CANCELLED' ? h('p', { class: 'callout warn' }, '취소된 접수입니다. 사유: ' + (stop.cancel_reason || '-')) : null,
    stop.revisit ? h('p', { class: 'callout info' }, '재방문 건입니다. 남은 품목만 표시하며, 이전에 수거한 수량에서 이어서 셉니다.') : null,
    stop.appt ? h('p', { class: 'memo' }, `방문 약속: ${stop.appt[0] || ''}~${stop.appt[1] || ''}`) : null,
    loadGuide(d.lines.map((l) => ({ name: l.name, spec: l.spec, qty: l.remaining ?? l.qty_confirmed }))),
    // 현장 동작: 도착 · 수거 전 사진(카메라를 바로 엶) · 문자. 길안내는 아래 고정 영역
    h('div', { class: 'grid3 field-acts' },
      btn(d.arrive ? `도착 ${hhmm(d.arrive.ts)} ✓` : '📍 도착', () => arrive(stop), 'opt arrive' + (d.arrive ? ' on' : ''), { 'aria-label': d.arrive ? `도착 기록됨 ${hhmm(d.arrive.ts)}, 다시 기록` : '도착' }),
      btn('📷 수거 전', () => openCamera(stop, 'BEFORE'), 'opt cam-quick', { 'aria-pressed': null, 'aria-label': '수거 전 사진 찍기' }),
      btn('✉ 문자', () => smsSheet(stop, d), 'opt sms', { disabled: purged || !stop.phone, 'aria-label': '문자' })),
    d.loc ? null : h('p', { class: 'small nav-none' }, `길안내: ${NO_LOC}` + (st.mapEnabled ? ' (아래 [위치 지정])' : '')),
    d.arrive ? h('p', { class: 'small' }, `도착 기록 ${hhmm(d.arrive.ts)}` + (d.arrive.acc != null ? ` · 위치 오차 약 ${d.arrive.acc}m` : ' · 위치 없음')) : null,
    smsLog.length ? h('p', { class: 'small sms-log' }, '문자 안내: ' + smsLog.map((e) => `${(smsTemplates().find((t) => t.id === e.body.template) || { label: e.body.template }).label} ${hhmm(e.ts)}`).join(', ')) : null,
    st.mapEnabled ? h('div', { class: 'grid2' },
      btn(d.loc ? '지도' : '위치 미지정', () => go(`#/map/${id}`), 'opt', { disabled: !d.loc }),
      btn(d.loc ? '위치 고치기' : '위치 지정', () => go(`#/pick/${id}`), 'opt')) : null);

  const contact = h('section', { class: 'card' + (ui.afterCall === id && d.contact === 'NOT_CONTACTED' ? ' ask' : '') },
    h('h2', {}, '연락 결과', ui.afterCall === id ? h('span', { class: 'hint warn' }, ' — 통화 결과를 골라 주세요') : null),
    h('div', { class: 'grid2' }, ...['REACHED', 'NO_ANSWER', 'CALLBACK', 'WRONG_NUMBER'].map((k) =>
      btn(LABEL.contact[k], async () => { ui.afterCall = null; await addEvent(stop, 'CONTACT', { result: k }); render(); }, d.contact === k ? 'opt on' : 'opt', { 'data-fk': `${id}:contact:${k}` }))),
    d.appt ? h('p', { class: 'callout info' }, `재방문 약속: ${d.appt.date} ${d.appt.start || ''}${d.appt.end ? '~' + d.appt.end : ''}`) : null,
    ['REACHED', 'CALLBACK'].includes(d.contact) && d.progress !== 'DONE' ? revisitForm(stop, d) : null,
    // 부재: 다음 할 일 세 개. 결과를 저장했으면 보이지 않는다. 저장은 결과 단추와 같은 경로(saveOutcome)
    d.contact === 'NO_ANSWER' && !d.outcome ? h('div', { class: 'absent-next', role: 'group', 'aria-label': '부재 다음 할 일' },
      h('p', { class: 'absent-head' }, '부재 — 다음 할 일을 고르세요'),
      btn('물건 나와 있음 → 수거 진행', () => goSection('st-items'), 'big absent-go'),
      btn('물건 없음 → 사진 찍고 미수거', () => runCollection(() => saveOutcome('NOT_COLLECTED', { preset: 'NOT_PUT_OUT' }))(), 'big absent-none', { disabled: resultUnsaved }),
      btn('나중에 다시 → 보류', () => runCollection(() => saveOutcome('ON_HOLD'))(), 'big absent-hold', { disabled: resultUnsaved })) : null);

  const touched = new Set(st.events.filter((e) => e.request_id === stop.request_id && e.kind === 'ITEM_RESULT').map((e) => e.body.line_id));
  const showLeft = (l) => touched.has(l.line_id) || !!d.outcome || ui.tried === id;
  // 스티커·필증 품목별 상태. '문제'는 이미 확인하고 수거 결정까지 끝낸 품목이라 다시 찾아갈 대상이 아니다.
  // 찾아갈 대상은 둘: 미확인(확인 기록 없음)과 처리 필요(문제를 확인했지만 수거 결정 전이거나, 수거하기로 했는데 미수거 사유가 남은 품목).
  const stickerReview = (l, sk) => !!sk && l.reason === 'NO_STICKER' && (sk.result === 'OK' || sk.decision === 'COLLECT');
  // 다 실어서 못 실은 사유 칸이 보이지 않는데 예전 미수거 사유만 남은 품목: 수량을 사실과 다르게 줄이지 않고 사유만 지울 수 있게 [이전 미수거 사유 해제]를 둔다.
  const reasonClearable = (l, sk) => stickerReview(l, sk) && !l.remaining;
  const clearStickerReason = async (line) => {
    await flushSteps();
    if (!current() || !S.isUnlocked() || collectionPending()) return;
    // 누른 시점의 기록으로 조건을 다시 본다. 수량·이전 수거량은 setLine이 지금 기록에서 그대로 가져오고 사유만 비운다(기존 ITEM_RESULT 정정 경로).
    const now = deriveStop(stop, source.events), item = now.lines.find((x) => x.line_id === line.line_id);
    if (!item || !reasonClearable(item, now.stickers[item.line_id])) return;
    await setLine(item, { reason: '' }, true);
  };
  const stickerState = (l) => {
    const sk = d.stickers[l.line_id];
    return !sk ? 'unchecked' : sk.result !== 'OK' && !sk.decision || stickerReview(l, sk) ? 'todo' : sk.result === 'OK' ? 'ok' : 'problem';
  };
  const stickerRow = (l) => {
    const sk = d.stickers[l.line_id], state = stickerState(l);
    return h('div', { class: 'chk', 'data-line': l.line_id, 'data-sticker': state },
      h('span', { class: 'section-label chk-label' }, `${l.name}${l.spec ? ' ' + l.spec : ''} · ${!sk ? '미확인' : sk.result === 'OK' ? '확인됨' : '문제 확인'}${state === 'todo' ? ' · 처리 필요' : ''}`),
      h('div', { class: 'chk-opts', role: 'group', 'aria-label': `${l.name} 스티커·신고필증` },
        ...['OK', 'MISSING', 'MISMATCH'].map((k) => btn(LABEL.sticker[k], () => runCollection(() => current() && stickerCheck(stop, l, k), { focusSticker: { line: l.line_id, result: k } })(), 'opt sk' + (sk && sk.result === k ? ' on' : '') + (k !== 'OK' ? ' sk-bad' : ''), { disabled: resultUnsaved, 'data-result': k, 'data-fk': `${l.line_id}:sticker:${k}` }))),
      sk ? h('p', { class: 'sk-note' }, `${LABEL.sticker[sk.result]}${sk.number ? ` (${sk.number})` : ''}${sk.result !== 'OK' ? ` → ${sk.decision === 'LEAVE' ? '미수거 결정' : sk.decision === 'COLLECT' ? '수거 결정' : '결정 전'}` : ''} · 이번 실은 ${Math.max(0, l.qty_collected - priorQty(stop, l))}${l.unit_label}`) : null,
      stickerReview(l, sk) ? h('p', { class: 'small sk-review' }, '미수거 사유가 남아 있습니다. 실은 수량·못 실은 사유와 수거 결과를 다시 확인하세요.') : null);
  };
  const increaseCollected = async (line) => {
    await flushSteps();
    if (!current() || !S.isUnlocked() || collectionPending()) return;
    const now = deriveStop(stop, source.events).lines.find((item) => item.line_id === line.line_id);
    if (!now || now.qty_collected !== now.qty_confirmed || now.qty_confirmed >= 9999 || KEEP_OUT.includes(now.reason)) return;
    const previous = priorQty(stop, now), unit = now.unit_label || '개';
    const min = now.qty_confirmed + 1;
    const n = await quantityInput(min, min, 9999, `새 누적 실은 수량 (${unit})`, {
      title: '수량 늘려 수거', applyLabel: '수량 늘리기',
      text: `${now.name}${now.spec ? ' · ' + now.spec : ''}. 이전 수거 ${previous}${unit}를 포함한 수량을 적으세요. 현장 수량과 실은 수량을 함께 바꿉니다. 금액이 늘면 수거 결과 저장 전에 확인합니다.`,
    });
    if (n == null || !current() || !S.isUnlocked() || collectionPending()) return;
    await setLine(now, { qty_confirmed: n, qty_collected: n }, true);
  };
  // 수량 한 줄: 기본은 "실은 수량 [− n +] / 현장 m개". 현장 수량 스테퍼는 [수량이 접수와 다름]을 눌러야 펼친다.
  // 현장 수량이 접수 수량과 이미 다르면(현장 추가 품목은 접수 수량이 없어 늘) 처음부터 펼치고 "현장 3개(접수 2)"로 강조한다.
  ui.qtyOpen = ui.qtyOpen || {};
  const quantityRows = (l) => {
    const unit = l.unit_label || '', received = l.kind === 'RECEIVED' ? l.qty_received : null;
    const differs = received == null || l.qty_confirmed !== received, key = `${id}:${l.line_id}`, confId = `qty-confirmed-${l.line_id}`;
    const open = differs || !!ui.qtyOpen[key];
    const collectedFocus = `${l.line_id}:collected`;
    const canIncrease = l.qty_confirmed < 9999 && !KEEP_OUT.includes(l.reason);
    const confirmedRow = h('div', { class: 'row confirmed', id: confId, hidden: !open }, h('span', {}, '현장 수량'),
      stepper(l.qty_confirmed, (n) => setLine(l, { qty_confirmed: n }, true), priorQty(stop, l), 9999, 350, `${l.name} 현장 수량`, { editable: true, unit, fk: `${l.line_id}:confirmed` }));
    const toggle = received != null && !differs ? btn('수량이 접수와 다름', () => {
      ui.qtyOpen[key] = !ui.qtyOpen[key];
      confirmedRow.hidden = !ui.qtyOpen[key]; toggle.setAttribute('aria-expanded', String(!!ui.qtyOpen[key]));
    }, 'ghost link qty-diff-toggle', { 'aria-expanded': String(open), 'aria-controls': confId, 'data-fk': `${l.line_id}:qty-diff` }) : null;
    return [
      // 360px에서도 한 줄로: 왼쪽에 "실은 수량"과 그 아래 "/ 현장 m개", 오른쪽에 스테퍼
      h('div', { class: 'row got' }, h('span', { class: 'qty-label' }, '실은 수량',
        h('span', { class: 'qty-of' + (received != null && differs ? ' diff' : '') }, received != null && differs ? `/ 현장 ${l.qty_confirmed}${unit}(접수 ${received})` : `/ 현장 ${l.qty_confirmed}${unit}`)),
        stepper(l.qty_collected, (n) => setLine(l, { qty_collected: n }, true), priorQty(stop, l), l.qty_confirmed, 350, `${l.name} 실은 수량`, {
          editable: true, unit, fk: collectedFocus,
          atMax: canIncrease ? () => runCollection(() => increaseCollected(l), { focusKey: `${collectedFocus}:+` })() : null,
          maxLabel: `${l.name} 현장·실은 수량 늘리기`,
        })),
      toggle, confirmedRow];
  };
  const stickerCounts = d.lines.reduce((counts, line) => { const sk = d.stickers[line.line_id]; counts[!sk ? 'unchecked' : sk.result === 'OK' ? 'ok' : 'problem']++; return counts; }, { ok: 0, problem: 0, unchecked: 0 });
  // 품목이 많을 때 요약의 '미확인 N'에서 첫 미확인 품목으로 바로 간다. 미확인이 없으면 처리 필요 품목으로, 둘 다 없으면 단추를 두지 않는다.
  // 이동만 한다: 확인·수량·결정 기록은 담당자가 그 품목의 단추를 직접 눌러야 남는다.
  const stickerTodo = d.lines.filter((line) => stickerState(line) === 'todo');
  const stickerUnchecked = d.lines.filter((line) => stickerState(line) === 'unchecked');
  const jumpLines = stickerUnchecked.length ? stickerUnchecked : stickerTodo;
  // 사유가 남은 품목은 필증 단추를 다시 눌러도 사유가 그대로라, 실제로 고칠 수 있는 위 품목 칸(못 실은 사유, 다 실어 사유 칸이 없으면 [이전 미수거 사유 해제])으로 보낸다.
  const jumpToItem = !stickerUnchecked.length && !!jumpLines.length && stickerReview(jumpLines[0], d.stickers[jumpLines[0].line_id]);
  const jumpSticker = () => {
    if (!current() || !S.isUnlocked()) return;  // 예전 화면에 남은 단추나 잠긴 뒤의 누름은 지금 화면을 움직이지 않는다
    const line = jumpLines[0];
    let block, target;
    if (jumpToItem) {
      block = [...lines.querySelectorAll('.line')].find((node) => node.dataset.itemLine === line.line_id);
      target = block?.querySelector('select.reason, .reason-clear') || block?.querySelector('.row.got .qty-value');
    } else {
      const key = `${line.line_id}:sticker:${d.stickers[line.line_id]?.result || 'OK'}`;
      target = [...stickerOptions.querySelectorAll('.chk-opts [data-fk]')].find((node) => node.dataset.fk === key);
      block = target?.closest('.chk');
    }
    if (!block || !target || target.disabled) return;
    view.querySelectorAll('.sk-jumped').forEach((node) => node.classList.remove('sk-jumped'));
    block.classList.add('sk-jumped');
    block.scrollIntoView({ behavior: reduceMotion() ? 'auto' : 'smooth', block: 'center' });
    target.focus({ preventScroll: true });
  };
  const jumpLabel = stickerUnchecked.length ? `미확인 ${jumpLines.length} · 첫 품목으로 ↓`
    : `처리 필요 ${jumpLines.length} · 첫 품목의 ${jumpToItem ? '수량·사유로 ↑' : '필증 결정으로 ↓'}`;
  const stickerJump = d.lines.length > 1 && jumpLines.length
    ? btn(jumpLabel, jumpSticker, 'sk-jump', { disabled: resultUnsaved, 'data-fk': `${id}:sticker-jump` }) : null;
  const stickerOptions = d.lines.length ? h('details', { class: 'sticker-options', open: ui.stickerOpen === id },
    h('summary', { onclick: (event) => { ui.stickerOpen = event.currentTarget.parentElement.open ? null : id; } },
      '스티커·필증 기록 (선택)', stickerCounts.problem ? h('span', { class: 'small sk-review' }, ` · 문제 ${stickerCounts.problem}`) : null),
    h('p', { class: 'sticker-summary' }, `스티커·필증: 확인 ${stickerCounts.ok} · 문제 ${stickerCounts.problem} · 미확인 ${stickerCounts.unchecked}`,
      ...(stickerTodo.length ? [' · ', h('span', { class: 'sk-todo-count' }, `확인한 품목 중 처리 필요 ${stickerTodo.length}`)] : [])),
    stickerJump,
    ...d.lines.map((line) => stickerRow(line))) : null;
  const lines = h('section', { class: 'card' }, h('h2', {}, '품목'),
    ...d.lines.map((l) => h('div', { class: 'line ' + (l.kind === 'FIELD' ? 'field' : 'orig'), 'data-item-line': l.line_id },
      h('div', { class: 'lhead' },
        h('div', { class: 'lname' }, h('em', { class: 'badge ' + (l.kind === 'FIELD' ? 'field' : 'neutral') }, l.kind === 'FIELD' ? '현장 추가' : '처음 접수'), h('strong', {}, itemLabel(l))),
        l.price == null ? h('span', { class: 'amt pending' }, '확인 대기') : h('span', { class: 'amt', 'aria-label': `금액 ${won(l.price * l.qty_confirmed)}` }, won(l.price * l.qty_confirmed))),
      h('div', { class: 'price' }, l.price == null ? '금액 확인 대기' : `${won(l.price)} / ${l.unit_label} × ${l.qty_confirmed}`),
      ...quantityRows(l),
      priorQty(stop, l) ? h('p', { class: 'small quantity-history' }, `이전 수거 ${priorQty(stop, l)}${l.unit_label} · `,
        h('strong', {}, `이번 추가 ${Math.max(0, l.qty_collected - priorQty(stop, l))}${l.unit_label}`), ` · 누적 ${l.qty_collected}${l.unit_label}`) : null,
      showLeft(l) ? h('div', { class: 'row' + (l.remaining ? ' left' : '') }, h('span', {}, '못 실은 수량'), h('span', { class: 'val' }, `${l.remaining} ${l.unit_label}`)) : null,
      l.remaining && showLeft(l) ? (() => {
        // 사유를 고르라고 한 뒤(ui.tried)에도 비어 있으면: 두꺼운 경고 테두리 + aria-invalid + 바로 아래 안내 글
        const need = !l.reason && ui.tried === id, noteId = `reason-need-${l.line_id}`;
        const sel = h('select', { class: 'reason' + (need ? ' need' : ''), 'aria-label': `${l.name} 못 실은 사유`, 'aria-invalid': need ? 'true' : null,
          'aria-describedby': need ? noteId : null, onchange: (e) => setLine(l, { reason: e.target.value }) },
          ...Object.entries(LABEL.reason).map(([k, t]) => h('option', { value: k, selected: k === l.reason }, t)));
        return need ? [sel, h('p', { class: 'reason-need-note', id: noteId }, '사유를 고르세요')] : sel;
      })() : null,
      // 자동으로 지우지 않는다: 담당자가 눌러야 사유만 비운 정정 기록이 한 건 남는다.
      reasonClearable(l, d.stickers[l.line_id]) ? [
        h('p', { class: 'small reason-stale-note' }, `다 실은 품목에 이전 미수거 사유(${LABEL.reason.NO_STICKER})가 남아 있습니다. 해제해도 수량은 그대로입니다.`),
        btn('이전 미수거 사유 해제', () => runCollection(() => clearStickerReason(l), { focusKey: `${l.line_id}:collected:value` })(), 'reason-clear',
          { disabled: resultUnsaved, 'data-fk': `${l.line_id}:reason-clear` })] : null)),
    btn('+ 현장 품목 추가', () => { ui.add = { stop: id, q: '', cat: '', items: [] }; go(`#/add/${id}`); }, 'big'));

  const f = d.fee;
  const units = Object.entries(f.qtyByUnit).map(([u, n]) => `${n}${u}`).join(' · ');
  const extra = feeExtra(d);
  const noticeLine = d.notice ? h('p', { class: 'callout info fee-notice' }, `추가 금액 안내: ${won(d.notice.extra)} · ${LABEL.feeResponse[d.notice.response] || d.notice.response} (${hhmm(d.notice.ts)})`) : null;
  // 계산 내역은 한 줄 요약으로 접는다. 접수 대비 증감·금액 확인 대기·추가 금액 안내가 있으면 처음부터 펼친다(직접 펼친 것은 다시 그려도 유지).
  const feeOpen = f.diff !== 0 || f.pendingCount > 0 || (extra > 0 && needsFeeNotice(d));
  const fee = h('details', { class: 'card fee', open: feeOpen || ui.feeOpen === id, ontoggle: (e) => { if (!feeOpen) ui.feeOpen = e.target.open ? id : null; } },
    h('summary', { class: 'fee-sum' },
      h('h2', {}, `${f.reductionRate ? '부과 금액' : '총 수수료'} ${f.final == null ? '미확정' : won(f.levied)} · 접수 대비 ${f.diff >= 0 ? '+' : ''}${won(f.diff)}`),
      h('span', { class: 'fee-more', 'aria-hidden': 'true' }, '▸ 자세히')),
    h('dl', {},
      h('dt', {}, '접수 당시 금액'), h('dd', {}, won(f.received)),
      h('dt', {}, '현장 추가분'), h('dd', {}, won(f.fieldAdded)),
      h('dt', {}, '확인된 소계'), h('dd', {}, won(f.confirmedSubtotal)),
      h('dt', {}, '접수 대비 증감'), h('dd', {}, (f.diff > 0 ? '+' : '') + won(f.diff)),
      h('dt', {}, '금액 확인 대기'), h('dd', {}, f.pendingCount + '건')),
    // 감면(PC 목록의 "rd"): 계산 금액 → 감면(율) → 부과 금액. 감면액은 원 단위 버림(PC와 같은 규칙), 현장 추가 품목에도 적용.
    f.reductionRate ? h('dl', { class: 'reduction', 'aria-label': '감면' },
      h('dt', {}, '계산 금액'), h('dd', {}, won(f.final)),
      h('dt', {}, `감면 (${f.reductionRate}%)`), h('dd', {}, f.reduction == null ? '미확정' : '−' + won(f.reduction))) : null,
    h('div', { class: 'total-box' + (f.final == null ? ' pending' : ''), role: 'group', 'aria-label': f.reductionRate ? '부과 금액' : '총 수수료' },
      h('span', { class: 'tb-label' }, f.reductionRate ? '부과 금액' : '총 수수료', h('small', {}, f.final == null ? '최종 금액 · 금액 확인 대기 있음' : f.reductionRate ? `감면 ${f.reductionRate}% 적용 · 주민이 낼 금액` : '최종 금액')),
      h('strong', { class: 'tb-val' }, f.final == null ? '미확정' : won(f.levied))),
    noticeLine,
    extra > 0 && needsFeeNotice(d) ? btn(`추가 금액 ${won(extra)} 안내 기록`, () => feeNotice(stop, d), 'big warn') : null,
    h('p', { class: 'small' }, `수량(단위별): ${units}. 금액은 현장 확인 수량 기준이며 수납 완료를 뜻하지 않습니다.`));

  // 사진: 카메라 입력은 화면 밖(몸통)에 하나씩 두고, 이 단추는 그것을 연다
  const photoIn = (phase) => {
    camInput(phase);
    return h('label', { class: 'btn big', for: 'cam-' + phase, onclick: () => { ui.photoTarget = { stopId: id, phase }; handoff(); } }, phase === 'BEFORE' ? '📷 수거 전' : '📷 수거 후');
  };
  const lineName = (lid) => { const l = d.lines.find((x) => x.line_id === lid); return l ? l.name : ''; };
  const photoFor = h('select', { 'aria-label': '사진을 묶을 품목', onchange: (e) => { ui.photoLine = { stop: id, line: e.target.value || null }; } },
    h('option', { value: '' }, '사진 대상: 접수 건 전체'),
    ...d.lines.map((l) => h('option', { value: l.line_id, selected: ui.photoLine && ui.photoLine.stop === id && ui.photoLine.line === l.line_id }, `사진 대상: ${l.name} ${l.spec || ''}`)));
  const thumbs = h('div', { class: 'thumbs' });
  for (const p of d.photos) {
    const img = h('img', { alt: p.phase === 'BEFORE' ? '수거 전' : '수거 후' });
    const phase = p.phase === 'BEFORE' ? '수거 전' : '수거 후', instant = new Date(p.taken_at || '');
    const detail = [phase, p.line_id ? lineName(p.line_id) : '접수 전체', Number.isFinite(instant.getTime())
      ? '촬영 ' + new Intl.DateTimeFormat('ko-KR', { dateStyle: 'medium', timeStyle: 'short', timeZone: 'Asia/Seoul' }).format(instant) : '촬영 시각 없음'].join(' · ');
    const open = h('button', { type: 'button', class: 'photo-thumb', 'aria-label': `${phase} 사진 크게 보기`,
      onclick: () => viewPhoto(detail, () => S.getSecureBytes('ph:' + p.photo_id), current) }, img, h('span', {}, '크게 보기'));
    const figure = h('figure', {}, open, h('figcaption', {}, (p.phase === 'BEFORE' ? '전' : '후') + (p.line_id ? ` · ${lineName(p.line_id)}` : '') + (Number.isFinite(instant.getTime()) ? ` · ${hhmm(p.taken_at)}` : '')));
    const previewCurrent = () => current() && img.isConnected && S.isUnlocked();
    const previewFailed = () => {
      if (!previewCurrent()) return;
      img.hidden = true;
      if (!figure.querySelector('.photo-preview-error')) figure.append(h('p', { class: 'small photo-preview-error', role: 'status' }, '사진 미리보기를 불러오지 못했습니다. 사진 기록은 유지됩니다.'));
    };
    img.addEventListener('error', previewFailed);
    thumbs.append(figure);
    // 사진 읽기는 잠금/화면 이동 뒤 끝날 수 있다. 옛 화면의 URL을 만들거나 키 잠금 오류를 밖으로 흘리지 않는다.
    S.getSecureBytes('ph:' + p.photo_id).then((b) => {
      if (!previewCurrent()) return;
      if (!b) { previewFailed(); return; }
      const u = URL.createObjectURL(new Blob([b], { type: 'image/jpeg' }));
      photoUrls.push(u); img.src = u;
    }).catch((error) => { if (error?.code !== 'LOCKED') previewFailed(); });
  }
  // 저장 대기 사진: 한 번이라도 저장에 실패했으면 '저장 중'이 아니라 아직 저장하지 못했다고 알리고 바로 다시 저장할 수 있게 한다.
  const mine = pendingPhotos.filter((p) => p.stopId === id), waiting = mine.length;
  const waitBox = !waiting ? null : mine.some((p) => p.fails)
    ? h('div', { class: 'callout warn pending-photo', role: 'alert' },
      h('p', {}, `사진 ${waiting}장을 아직 저장하지 못했습니다. 잠시 뒤 다시 저장합니다 — 앱을 닫지 마세요.`),
      btn('사진 다시 저장', async () => { await flushPhotos(true); if (current()) render(); }))
    : h('p', { class: 'callout info pending-photo', role: 'status' }, `사진 ${waiting}장 저장 중…`);
  // 끝내 저장하지 못한 사진: 원본이 없으므로 다시 찍어야 한다. 같은 단계를 다시 찍어 저장하면 안내가 사라진다.
  const retakes = photoRetakes().filter((r) => r.stopId === id);
  const retakeBox = !retakes.length ? null : h('div', { class: 'callout bad photo-retake', role: 'alert' },
    h('p', {}, h('strong', {}, `저장하지 못한 사진 ${retakes.length}장`),
      ` (${[...new Set(retakes.map((r) => (r.phase === 'BEFORE' ? '수거 전' : '수거 후')))].join(' · ')}) — 그림 파일을 읽지 못해 남아 있지 않습니다. 위 단추로 다시 찍어 주세요.`),
    btn('다시 찍지 않고 안내 지우기', async () => { await clearRetakes((r) => r.stopId === id); if (current()) render(); }, 'ghost'));
  const photos = h('section', { class: 'card' }, h('h2', {}, `사진 ${d.photos.length}장`), d.lines.length > 1 ? photoFor : null, h('div', { class: 'grid2' }, photoIn('BEFORE'), photoIn('AFTER')),
    waitBox, retakeBox, thumbs,
    h('p', { class: 'small' }, '사진은 앱 안에만 암호화 저장되며 갤러리에 남지 않습니다. 찍은 시각(과 허용했으면 위치)이 함께 기록됩니다.'));

  const msg = msgBox();
  const freezeCollection = () => {
    if (helpButton) helpButton.disabled = true;
    for (const section of [lines, outcome]) section.querySelectorAll('button,input,select,textarea').forEach((element) => { element.disabled = true; });
    const nextButton = dock.querySelector('.dock-next');
    if (nextButton) { nextButton.disabled = true; nextButton.textContent = '저장 중…'; }
  };
  const runCollection = (fn, { retry = false, focusSticker = null, focusKey = null } = {}) => () => {
    if (!current() || writes.has(id)) return;
    if (collectionPending() && !retry) { ui.tried = id; ui.outcomeMsg = '대기 중인 수거 기록을 먼저 다시 저장하세요.'; render(); return; }
    const operation = { kind: 'collection' };
    operation.promise = Promise.resolve().then(async () => {
      try { await fn(); }
      catch (error) { if (current()) { ui.tried = id; ui.outcomeMsg = errMsg(error); } }
      finally {
        if (writes.get(id) === operation) writes.delete(id);
        if (current()) {
          await render();
          if (focusSticker && owned() && location.hash === route) {
            const row = [...document.querySelectorAll('.chk')].find((node) => node.dataset.line === focusSticker.line);
            row?.querySelector(`[data-result="${focusSticker.result}"]`)?.focus({ preventScroll: true });
          }
          if (focusKey && owned() && location.hash === route) {
            document.querySelector(`[data-fk="${CSS.escape(focusKey)}"]:not(:disabled)`)?.focus({ preventScroll: true });
          }
        }
      }
    });
    writes.set(id, operation); freezeCollection();
    return operation.promise;
  };
  // 결과(ATTEMPT)를 저장하면 알림 대신 결과 저장 띠, 다시 저장 같은 것은 기존 알림
  const savedResult = (saved, text, outcomeKey = null) => {
    if (!current()) return;
    if (saved) {
      ui.tried = null; ui.outcomeMsg = '';
      if (outcomeKey && ui.photoThen?.id === id) delete ui.photoThen;
      if (outcomeKey) savedBand = { source, id, route, text: `${stop.seq}번 · ${LABEL.outcome[outcomeKey]}로 저장됨${text ? ` ${text}` : ''}`, until: Date.now() + SAVED_BAND_MS };
      else toast(text);
    } else { ui.tried = id; ui.outcomeMsg = '수거 기록을 저장하지 못했습니다. 앱을 닫지 말고 저장 다시 시도를 눌러 주세요.'; }
  };
  const retryCollection = runCollection(async () => {
    const saved = await commit();
    savedResult(saved, '수거 기록을 다시 저장했습니다');
  }, { retry: true });
  // 추가 금액을 거부했거나 스티커가 없어 두고 가기로 한 품목은 [전부 실음]에서도 싣지 않은 채로 둔다
  const fillAll = async () => {
    await flushSteps();
    if (!current()) return null;
    const cur = deriveStop(stop, st.events);
    for (const l of cur.lines) {
      if (!current()) return null;
      if (!KEEP_OUT.includes(l.reason) && l.qty_collected !== l.qty_confirmed) await addEvent(stop, 'ITEM_RESULT', { line_id: l.line_id, line_kind: l.kind, qty_confirmed: l.qty_confirmed, qty_collected: l.qty_confirmed, reason: '' });
    }
    if (!current()) return null;
    return deriveStop(stop, st.events);
  };
  const fail = (t) => { ui.tried = id; ui.outcomeMsg = t; };
  // 일부 수거·미수거·보류 저장(결과 단추·부재 다음 할 일·사진 뒤 확인이 함께 쓴다). 사유가 빠진 품목이 있으면 사유 시트를 열고,
  // 고른 사유를 품목마다 ITEM_RESULT로 남긴 뒤 같은 흐름으로 ATTEMPT를 저장한다(이벤트 규격 그대로).
  const saveOutcome = async (k, { preset = '' } = {}) => {
    // 사유·수량을 고른 직후 누르면 화면이 아직 다시 그려지기 전일 수 있다: 모아 둔 수량을 먼저 저장하고 지금 기록으로 판단
    await flushSteps();
    if (!current()) return;
    let d = deriveStop(stop, st.events);
    let left = d.lines.filter((l) => l.remaining > 0);
    if (k !== 'ON_HOLD' && !left.length) return fail('못 실은 품목이 없습니다. 모두 실었으면 [전부 실음 · 수거 완료]를 누르세요.');
    if (k === 'PARTIAL' && !d.lines.some((l) => l.qty_collected > 0)) return fail('실은 품목이 없으면 미수거로 저장하세요.');
    if (k === 'NOT_COLLECTED' && d.lines.some((l) => l.qty_collected > 0)) return fail('실은 품목이 있으면 일부 수거로 저장하세요.');
    const missing = k === 'ON_HOLD' ? [] : left.filter((l) => !l.reason);
    if (missing.length) {
      const picked = await reasonSheet(stop, k, missing, preset);
      if (!current()) return;
      // 시트를 닫으면 지금처럼 품목 칸의 사유 칸을 강조해 안내한다
      if (!picked) return fail('못 실은 품목마다 사유를 골라 주세요 (위 품목 칸).');
      for (const l of missing) {
        if (!current()) return;
        const now = deriveStop(stop, st.events).lines.find((x) => x.line_id === l.line_id) || l;
        await addEvent(stop, 'ITEM_RESULT', { line_id: l.line_id, line_kind: l.kind, qty_confirmed: now.qty_confirmed, qty_collected: now.qty_collected, reason: picked[l.line_id] });
      }
      if (!current()) return;
      d = deriveStop(stop, st.events); left = d.lines.filter((l) => l.remaining > 0);
    }
    const body = { outcome: k };
    // 부재·배출 안 됨으로 미수거: 사진 또는 "사진 불가" 이유가 있어야 한다
    if (k === 'NOT_COLLECTED' && (d.contact === 'NO_ANSWER' || left.some((l) => l.reason === 'NOT_PUT_OUT')) && !d.photos.length && !pendingPhotos.some((p) => p.stopId === id)) {
      const why = await evidence(stop, d, k);
      if (!why || !current()) return;
      body.no_photo_reason = why;
    }
    if (k === 'PARTIAL' && needsFeeNotice(d) && !(await feeNotice(stop, d))) return;
    // 보류는 남은 품목을 모두 재방문 대상으로 넘기므로 저장 전에 한 번 확인한다
    if (k === 'ON_HOLD' && !(await ask(`${stop.seq}번을 보류로 저장합니다. 남은 품목은 재방문 대상이 됩니다.`, '보류로 저장', { title: '보류로 저장' }))) return;
    if (!current()) return;
    ui.tried = null; ui.outcomeMsg = '';
    if (ui.photoThen?.id === id) delete ui.photoThen;
    savedResult(await addEvent(stop, 'ATTEMPT', checkedVisit(body, d)), '', k);
  };
  const outMsg = h('p', { class: 'msg err', role: 'alert' }, ui.outcomeMsg && ui.tried === id ? ui.outcomeMsg : '');
  // 저장한 결과가 지금 기록과 맞으면 결과 단추 4개를 선택형으로 그린다: 저장된 것만 ✓ + 선택 모양(aria-pressed), 큰 주 단추 없음.
  // ✓는 읽지 않게(aria-hidden) 해서 단추 이름은 그대로 두고, 선택 여부는 aria-pressed로 알린다.
  const chosen = d.outcome && resultConfirmed ? d.outcome : null;
  if (!labelTicks.has(source)) labelTicks.set(source, new Map());
  const ticks = labelTicks.get(source), loadedNow = d.lines.some((l) => l.qty_collected > priorQty(stop, l));
  if (chosen && (d.labelsChecked || !loadedNow || ticks.get(id))) ticks.delete(id); // 풀린 안내(null)는 다시 확인할 때까지 남긴다
  else if (!resultUnsaved && ticks.get(id) && ticks.get(id) !== labelBasis(d)) ticks.set(id, null);
  const labelsSaved = !!chosen && d.labelsChecked;
  // PC에 알릴 확인 범위: 품목마다 이번 수거가 시작한 개수(이전 수거분). PC는 이 뒤에 실은 것만 확인된 것으로 본다.
  // 스티커를 없음·불일치로 적은 품목은 뺀다. PC는 범위에 없는 품목을 보류한다(적은 뒤 자정을 넘겨 저장해도 그렇다).
  const labelsFrom = (now) => Object.fromEntries(now.lines.filter((l) => l.qty_collected > priorQty(stop, l) && (now.stickers[l.line_id]?.result ?? 'OK') === 'OK')
    .map((l) => [l.line_id, priorQty(stop, l)]));
  const labelsChecked = h('input', { type: 'checkbox', checked: labelsSaved || !!ticks.get(id),
    disabled: resultUnsaved || labelsSaved || (!!chosen && !loadedNow) });
  // 결과를 저장한 뒤 표시하면 같은 결과에 확인을 더해 다시 저장한다(앞 기록은 그대로 남는다)
  const saveLabelCheck = runCollection(async () => {
    await flushSteps();
    if (!current()) return;
    const now = deriveStop(stop, st.events);
    if (now.resultNeedsConfirmation) { ticks.set(id, labelBasis(now)); return; }
    savedResult(await addEvent(stop, 'ATTEMPT', { outcome: now.outcome, ...(now.noPhotoReason ? { no_photo_reason: now.noPhotoReason } : {}), labels_checked: true, labels_from: labelsFrom(now) }),
      '(배출표 확인)', now.outcome);
  });
  labelsChecked.addEventListener('change', async () => {
    if (chosen) { saveLabelCheck(); return; }
    if (!labelsChecked.checked) { ticks.delete(id); return; }
    ticks.set(id, labelBasis(deriveStop(stop, st.events))); labelNote.hidden = true;
    await flushSteps(); // 방금 누른 수량이 아직 저장 전이면 그 수량까지 보고 표시한 것이다
    if (!owned()) return;
    const basis = labelBasis(deriveStop(stop, st.events));
    if (ticks.get(id) !== basis) { ticks.set(id, basis); if (location.hash === route) await render(); }
  });
  const labelNote = h('p', { class: 'small warn', role: 'status' }, '수량이 바뀌어 배출표 확인 표시를 풀었습니다. 실물을 다시 확인하고 표시해 주세요.');
  labelNote.hidden = ticks.get(id) !== null;
  // 확인은 표시한 때의 수량에만 붙인다. now=저장할 수량, before=[전부 실음]으로 채우기 전 수량.
  // 아무것도 싣기 전에 표시하고 [전부 실음]을 누른 것은 채운 수량 전체를 확인한 것이다. 그 밖에 수량이 달라졌으면 붙이지 않고 다시 묻는다.
  const checkedVisit = (body, now, before = now) => {
    const loaded = (x) => x.lines.some((l) => l.qty_collected > priorQty(stop, l));
    const seen = labelsSaved ? labelBasis(d) : ticks.get(id);
    // 품목별 스티커 확인도 같은 범위로 본다. 이번에 실은 것이 없으면 빈 범위를 보내 앞서 실은 것까지 확인된 것으로 보지 않게 한다
    if (Object.keys(now.stickers).length) body = { ...body, labels_from: labelsFrom(now) };
    if (!loaded(now) || !seen) return body;
    if (seen === labelBasis(now) || (!labelsSaved && !loaded(before) && seen === labelBasis(before))) return { ...body, labels_checked: true, labels_from: labelsFrom(now) };
    ticks.set(id, null);
    return body;
  };
  const choiceLabel = (k, text) => (chosen === k ? [h('span', { class: 'sel-mark', 'aria-hidden': 'true' }, '✓ '), text] : text);
  const outcome = h('section', { class: 'card' }, h('h2', { id: 'st-result-title', tabindex: '-1' }, '수거 결과', d.outcome ? h('span', { class: 'hint ' + (chosen ? 'ok' : 'warn') },
    (resultUnsaved ? ' — 저장 대기: ' : d.resultNeedsConfirmation ? ' — 결과 재확인 필요: ' : ' — 저장됨: ') + LABEL.outcome[d.outcome]) : null),
    d.resultNeedsConfirmation ? h('p', { class: 'callout warn', role: 'status' }, '수량이나 품목이 바뀌었습니다. 실제 수거 결과를 다시 선택해 저장하세요.') : null,
    pendingSave ? h('div', { class: 'callout bad', role: 'alert' }, h('strong', {}, '수거 기록 저장 대기'),
      h('p', { class: 'small' }, '이 창의 수량·결과는 남아 있습니다. 같은 기록을 다시 저장하며 새 수거 기록을 만들지 않습니다.'),
      btn('저장 다시 시도', retryCollection, 'primary big')) : null,
    h('label', { class: 'row' }, labelsChecked, '이번 수거 수량만큼 실물 배출표를 확인했습니다'),
    labelNote,
    h('p', { class: 'small' }, '배출표가 없는 물품은 현장에 남기세요. 실물 확인이 빠진 수거분은 PC에서 대조할 때까지 마감이 보류됩니다.'),
    // 가장 흔한 경우를 한 번에: 모든 품목을 실은 것으로 채우고 완료 저장
    btn(choiceLabel('DONE', '전부 실음 · 수거 완료'), runCollection(async () => {
      await flushSteps();
      if (!current()) return;
      const d = deriveStop(stop, st.events);
      const changed = d.lines.filter((l) => !KEEP_OUT.includes(l.reason) && l.qty_collected !== l.qty_confirmed);
      const entered = new Set(source.events.filter((e) => e.request_id === id && e.kind === 'ITEM_RESULT'
        && !(e.seq <= (stop.since_seq || 0)) && (!stop.pc_collection_ver || e.base_req_ver >= stop.pc_collection_ver && e.body?.pc_collection_ver === stop.pc_collection_ver)).map((e) => e.body.line_id));
      if (changed.length && (d.resultNeedsConfirmation || changed.some((l) => entered.has(l.line_id)))) {
        const summary = changed.map((l) => `${l.name}: ${l.qty_collected}${l.unit_label} → ${l.qty_confirmed}${l.unit_label}`).join('\n');
        if (!(await ask(`입력한 수량을 아래처럼 채우고 수거 완료로 저장합니다.\n${summary}`, '수량 채우고 완료', { title: '수량을 채우고 완료할까요?' })) || !current()) return;
      }
      if (needsFeeNotice(d) && !(await feeNotice(stop, d))) return;
      if (!current()) return;
      ui.tried = null; ui.outcomeMsg = '';
      const after = await fillAll();
      if (!after || !current()) return;
      const left = after.lines.filter((l) => l.qty_collected < l.qty_confirmed);
      if (left.length) { savedResult(await addEvent(stop, 'ATTEMPT', checkedVisit({ outcome: 'PARTIAL' }, after, d)), `(안 싣기로 한 품목 ${left.length}개는 남김)`, 'PARTIAL'); return; }
      savedResult(await addEvent(stop, 'ATTEMPT', checkedVisit({ outcome: 'DONE' }, after, d)), '', 'DONE');
    }), chosen ? 'opt big' + (chosen === 'DONE' ? ' on' : '') : 'primary huge', { disabled: pendingSave || busySave, 'data-fk': `${id}:result:DONE` }),
    outMsg,
    h('div', { class: 'grid3' }, ...['PARTIAL', 'NOT_COLLECTED', 'ON_HOLD'].map((k) => btn(choiceLabel(k, LABEL.outcome[k]), runCollection(() => saveOutcome(k)),
      chosen === k ? 'opt on' : 'opt', { disabled: pendingSave || busySave, 'data-fk': `${id}:result:${k}` }))),
    d.outcome ? h('div', { class: 'result-sum' },
      h('p', {}, `${resultUnsaved ? '저장 대기 결과' : d.resultNeedsConfirmation ? '이전 저장 결과' : '저장된 결과'}: ${LABEL.outcome[d.outcome]}`),
      h('p', { class: 'small' }, d.resultNeedsConfirmation ? '변경한 수량에 맞게 수거 결과를 다시 저장해야 합니다.' : '수량을 다시 바꿨다면 수거 결과도 다시 골라 저장하세요.'),
      d.notice ? h('p', {}, `추가 금액 ${won(d.notice.extra)}: ${LABEL.feeResponse[d.notice.response] || d.notice.response}`) : null,
      d.noPhotoReason ? h('p', {}, `사진 불가 사유: ${LABEL.noPhoto[d.noPhotoReason] || d.noPhotoReason}`) : null,
      Object.values(d.stickers).some((x) => x.result !== 'OK') ? h('p', {}, '스티커·필증 문제 품목 있음') : null) : null,
    btn('품목 수량을 모두 실음으로 채우기', runCollection(async () => { await fillAll(); }), 'ghost link', { disabled: pendingSave || busySave }),
    h('p', { class: 'small quantity-fill-hint' }, '수량 채우기 뒤에도 수거 결과를 선택해 저장하세요.'),
    stickerOptions,
    msg);
  const memo = h('section', { class: 'card memo-card' }, h('h2', {}, '메모'), fieldMemo(stop, d));

  // PC 입력 도움(거의 안 씀)은 맨 아래 접수 변경 요청·접수 관리 카드 안에 둔다(조건은 그대로: 개인정보 정리 전)
  const manage = isSolo() ? h('section', { class: 'card manage-card' }, h('h2', {}, '접수 관리'),
    h('p', { class: 'small' }, `원본 ${stop.req_ver}번째 버전 · 수정 ${(stop.versions || []).length}회`),
    h('div', { class: 'grid2' },
      btn('접수 수정', () => { ui.form = null; go(`#/intake/${id}`); }, 'opt', { disabled: stop.status === 'CANCELLED' || purged }),
      btn('접수 취소', async () => {
        const r = await sheet({ title: '접수 취소', text: '취소 사유를 적어 주세요. 기록은 지워지지 않습니다.', input: { label: '취소 사유', placeholder: '예: 주민이 직접 처리', required: '취소 사유를 적어 주세요.' },
          choices: [{ label: '취소로 기록', value: true, cls: 'danger', needInput: true }], cancel: '돌아가기' });
        if (!r || !r.text) return;
        stop.status = 'CANCELLED'; stop.cancel_reason = r.text; stop.cancelled_at = new Date().toISOString();
        await savedToast(commit(), '취소로 기록했습니다'); render();
      }, 'opt', { disabled: stop.status === 'CANCELLED' })),
    (stop.versions || []).length ? h('ul', { class: 'small list' }, ...stop.versions.slice().reverse().map((v) => h('li', {}, `${v.at.slice(0, 16).replace('T', ' ')} · ${v.reason}`))) : null,
    helpButton) : pcManage(stop, purged, helpButton);
  // 아래 고정 영역: 장갑 낀 손으로도 누르기 쉬운 전화·다음 지점
  const seqList = (isSolo() ? st.requests.filter((r) => r.planned_date === stop.planned_date && r.status !== 'CANCELLED').sort((a, b) => a.seq - b.seq)
    : pcStops().filter((x) => !x.removed && !(x.field && x.planned_date !== pcWorkDate())));
  // 다음 지점: 홈 '지금 할 일'과 같은 기준(결과 미기록·재확인 필요)으로 뒤 번호부터, 없으면 앞 번호로 돌아가 찾는다.
  const next = nextToVisit(seqList, stop, st.events);
  // 결과 선택 영역으로 이동하는 버튼은 실제 저장과 구분한다. 저장한 뒤에만 다음 지점으로 이동한다.
  // 결과를 저장하면 중간 하차 또는 다음 지점으로 안내한다.
  const saved = resultConfirmed && (d.outcome || stop.status === 'CANCELLED');
  const mid = seqList.includes(stop) && (saved || pendingSave) ? intermediateUnload(st, todayKST(), seqList) : null;
  const final = saved && !mid && !next && !busySave && !pendingSave && !collectionPending() ? finalUnloadState(st, todayKST()) : null;
  const goFinal = final?.ready && final.hasLoad && !final.recorded;
  const back = ui.stopBackTo || '#/home';
  const nextRoute = mid?.route || (next ? `#/stop/${next.request_id}` : goFinal ? '#/unload/final' : back);
  const nextLabel = mid ? (mid.pending ? '중간 하차 저장 확인' : '중간 하차 기록')
    : next ? `다음 ${next.seq}번 ▶` : goFinal ? '최종 하차 기록' : `${backName(back)}${ro(backName(back))}`;
  const dock = h('nav', { class: 'dock four', 'aria-label': '빠른 동작' },
    btn('←', () => go(back), 'dock-back', { 'aria-label': `${backName(back)}${ro(backName(back))} 돌아가기` }),
    mid ? h('span') : saved && next ? btn(`${next.seq}번 전화`, () => dial(next), 'dock-call', { disabled: !!next.pii_purged || !next.phone })
      : btn('전화', () => dial(stop), 'dock-call', { disabled: purged || !stop.phone }),
    mid ? (mid.pending || !NAV.hasCoord(mid.site) ? h('span') : navBtn('반입지 길안내', null, mid.site, NAV.navLabel('UNLOAD'), 'dock-nav'))
      : saved ? (next ? navBtn(`${next.seq}번 길안내`, next, deriveStop(next, st.events).loc, NAV.navLabel(next.seq), 'dock-nav') : h('span'))
      : navBtn('길안내', stop, d.loc, NAV.navLabel(stop.seq), 'dock-nav'),
    busySave ? btn('저장 중…', null, 'primary dock-next', { disabled: true })
      : mid?.pending || saved ? btn(nextLabel, () => go(nextRoute), 'primary dock-next')
      : pendingSave ? btn('저장 다시 시도', retryCollection, 'primary dock-next')
      : btn(d.resultNeedsConfirmation ? '수거 결과 재확인 ↓' : '수거 결과 선택 ↓', () => goSection('st-result'), 'primary dock-next'));
  // 단계 표시: 연락 → 품목 → 사진 → 결과. 누르면 그 단계로 스크롤한 뒤 그 구역 제목에 초점(스크린리더·키보드가 따라가게), 끝난 단계는 ✓
  const goSection = (sid) => {
    const section = document.getElementById(sid);
    if (!section) return;
    section.scrollIntoView({ behavior: reduceMotion() ? 'auto' : 'smooth', block: 'start' });
    const title = section.querySelector('h2');
    if (title) { title.tabIndex = -1; title.focus({ preventScroll: true }); }
  };
  contact.id = 'st-contact'; lines.id = 'st-items'; photos.id = 'st-photos'; outcome.id = 'st-result';
  const itemsDone = d.lines.length > 0 && st.events.some((e) => e.request_id === stop.request_id && e.kind === 'ITEM_RESULT');
  const steps = [['st-contact', '연락', d.contact !== 'NOT_CONTACTED'], ['st-items', '품목', itemsDone], ['st-photos', '사진', d.photos.length > 0], ['st-result', '결과', !!d.outcome && resultConfirmed]];
  const nextStep = d.outcome && resultConfirmed ? null : steps.find(([, , done]) => !done);
  const stepNav = h('nav', { class: 'steps', 'aria-label': '처리 단계' }, ...steps.map(([sid, label, done], i) =>
    h('a', { href: '#', class: 'step' + (done ? ' done' : '') + (nextStep && nextStep[0] === sid ? ' next' : ''), 'aria-current': nextStep && nextStep[0] === sid ? 'step' : null,
      'aria-label': `${i + 1}단계 ${label}, ${done ? '완료' : '남음'}`, onclick: (e) => { e.preventDefault(); goSection(sid); } },
      h('span', { class: 'n' }, done ? '✓' : String(i + 1)), h('span', {}, label))));
  // 머리 칩: 저장 대기·재확인은 그대로, 그 밖은 목록과 같은 판정(stopState) — 결과 없이 수량만 넣었으면 '결과 미저장'(경고색)과 실은 양
  const state = stopState(stop, d);
  const headChip = resultUnsaved || d.resultNeedsConfirmation
    ? h('span', { class: 'badge state field' }, resultUnsaved ? '저장 대기' : '결과 재확인 필요')
    : h('span', { class: `badge state ${stateBadge(state)}` }, state.label, state.loaded ? h('small', { class: 'badge-sub' }, state.loaded) : null);
  // 결과 저장 띠(5초): 이 창·이 화면에서 방금 저장한 결과만. 저장 대기·저장 중에는 띄우지 않는다.
  const bandLeft = savedBand && savedBand.source === source && savedBand.id === id && savedBand.route === route && !resultUnsaved ? savedBand.until - Date.now() : 0;
  if (savedBand && savedBand.id === id && savedBand.until <= Date.now()) savedBand = null;
  const band = bandLeft > 0 ? h('div', { class: 'saved-band', role: 'status' }, h('span', { class: 'saved-band-text' }, savedBand.text),
    btn('결과 바꾸기', () => {
      band.remove(); savedBand = null;
      document.getElementById('st-result')?.scrollIntoView({ behavior: reduceMotion() ? 'auto' : 'smooth', block: 'start' });
      document.getElementById('st-result-title')?.focus({ preventScroll: true });
    }, 'ghost saved-band-change')) : null;
  if (band) setTimeout(() => { band.remove(); if (savedBand && savedBand.until <= Date.now()) savedBand = null; }, bandLeft);
  // 증거 사진을 찍으러 갔다가 사진이 저장되면: "사진 저장됨 — [미수거로 저장]" 확인 한 번(하단 바 바로 위)
  const then = ui.photoThen?.id === id ? ui.photoThen : null;
  const photoThen = then && d.photos.length && !band && !resultUnsaved ? h('div', { class: 'photo-then', role: 'status' },
    h('span', { class: 'photo-then-text' }, '사진 저장됨 —'),
    btn(`${LABEL.outcome[then.outcome]}로 저장`, () => runCollection(() => saveOutcome(then.outcome))(), 'photo-then-save')) : null;
  view = h('main', { class: 'with-dock' },
    h('header', { class: 'bar' }, backBtn(ui.stopBackTo || '#/home'), h('h1', { class: 'bar-title' }, `${stop.seq}번`), headChip),
    stepNav, info, contact, lines, photos, outcome, fee, memo, manage, band, photoThen, dock);
  if (pendingSave || busySave) lines.querySelectorAll('button,input,select,textarea').forEach((element) => { element.disabled = true; });
  if (activeWrite) activeWrite.promise.then(() => { if (current()) render(); }, () => { if (current()) render(); });
  return view;
}

// ------------------------------------------------------------ PC 연결 방식: 접수 변경 요청 (정정·취소). PC가 원본이라 바로 바꾸지 않고 사무실 확인을 거친다.
const FIX_LABEL = { name: '이름', phone: '연락처', address: '주소', spot_note: '상세 위치', planned_date: '예정일' };
const CANCEL_REQ = [['RESIDENT', '주민 취소'], ['DUPLICATE', '중복 접수'], ['ITEM_REFUSED', '품목 불가'], ['OUT_OF_AREA', '관할 밖'], ['OTHER', '기타']];
function pcManage(stop, purged, helpButton = null) {
  const id = stop.request_id;
  const reqs = changeReqs(id);
  const state = (e) => (e.seq > st.releasedSeq ? '보내기 전 (결과 보내기 때 함께)' : 'PC로 보냄 · 사무실 확인 뒤 새 목록에 반영');
  const text = (e) => {
    if (e.kind === 'CANCEL_REQUEST') return `취소 요청 · ${(CANCEL_REQ.find(([k]) => k === e.body.code) || [, e.body.code])[1]}${e.body.text ? ` (${e.body.text})` : ''}`;
    const f = e.body.fields || {};
    const keys = Array.isArray(f) ? f : Object.keys(f);
    return '정정 요청 · ' + keys.map((k) => (Array.isArray(f) ? FIX_LABEL[k] || k : `${FIX_LABEL[k] || k} → ${k === 'phone' ? fmtPhone(f[k]) : f[k] || '(비움)'}`)).join(', ');
  };
  const cancelReq = async () => {
    const r = await sheet({ title: '취소 요청', text: '주민이 취소했거나 수거할 수 없는 건이면 사유를 골라 PC로 요청합니다. PC 담당자가 확인한 뒤 취소되며, 기록은 지워지지 않습니다. 적은 내용은 결과 파일에 암호화되어 PC로 갑니다 — 이름·연락처 등 개인정보를 적지 마세요.',
      input: { label: '내용 (기타는 필수, 개인정보 적지 않기)', placeholder: '예: 주민이 직접 처리함', required: '기타 사유를 적어 주세요.' },
      choices: CANCEL_REQ.map(([v, l]) => ({ label: l, value: v, cls: v === 'RESIDENT' ? 'danger' : '', needInput: v === 'OTHER' })), cancel: '돌아가기' });
    if (!r || !r.value) return;
    await addEvent(stop, 'CANCEL_REQUEST', { code: r.value, text: (r.text || '').slice(0, 200) });
    toast('취소 요청을 남겼습니다. 결과 보내기 때 PC로 갑니다'); render();
  };
  return h('section', { class: 'card manage-card' }, h('h2', {}, '접수 변경 요청'),
    h('p', { class: 'small' }, 'PC가 원본입니다. 주민에게 들은 바뀐 연락처·주소·날짜나 취소를 요청으로 보내면, 사무실이 확인해 반영하고 다음 목록에 나옵니다.'),
    fieldEditable(id) ? h('div', {}, h('p', { class: 'small' }, '아직 PC로 보내지 않은 접수라 바로 고칠 수 있습니다.'),
      btn('접수 고치기 (보내기 전)', () => { ui.form = null; go(`#/intake/${id}`); }, 'primary big')) : null,
    h('div', { class: 'grid2' },
      btn('정정 요청', () => { ui.fix = null; go(`#/fix/${id}`); }, 'opt', { disabled: purged || stop.status === 'CANCELLED' || !!fieldEditable(id) }),
      btn('취소 요청', cancelReq, 'opt', { disabled: stop.status === 'CANCELLED' || cancelAsked(id) })),
    reqs.length ? h('ul', { class: 'small list' }, ...reqs.map((e) => {
      const np = e.kind === 'CORRECTION' && e.body.fields && !Array.isArray(e.body.fields) ? e.body.fields.phone : null;
      return h('li', {}, text(e), h('br'), h('span', { class: 'muted' }, state(e)),
        np ? btn(`새 번호로 전화 ${fmtPhone(np)}`, async () => { await addEvent(stop, 'DIAL_INTENT', { to: 'CORRECTION' }); ui.afterCall = id; handoff(); openExternal('tel:' + np); }, 'opt call-new') : null);
    })) : null,
    helpButton);
}
function screenFix(id) {
  const stop = findStop(id);
  if (!stop || stop.pii_purged) { go('#/home'); return h('main'); }
  const cur = { name: stop.name || '', phone: digits(stop.phone), address: stop.address || '', spot_note: stop.spot_note || '', planned_date: stop.planned_date || pcWorkDate() };
  if (!ui.fix || ui.fix.id !== id) ui.fix = { id, ...cur, phone: fmtPhone(cur.phone), reason: '' };
  const f = ui.fix;
  const fld = (key, label, attrs = {}) => {
    const input = h('input', { class: 'search', autocomplete: 'off', value: f[key], ...attrs });
    input.addEventListener('input', () => { f[key] = input.value; });
    return h('label', { class: 'fld' }, h('span', {}, label), input);
  };
  const msg = msgBox();
  const save = btn('정정 요청 남기기', async () => {
    const nv = { name: f.name.trim(), phone: digits(f.phone), address: f.address.trim(), spot_note: f.spot_note.trim(), planned_date: f.planned_date };
    if (!nv.name) return say(msg, '이름을 적어 주세요.', true);
    if (!/^0\d{8,10}$/.test(nv.phone)) return say(msg, '연락처를 확인해 주세요. (0으로 시작하는 9~11자리)', true);
    if (!nv.address) return say(msg, '주소를 적어 주세요.', true);
    if (!nv.planned_date) return say(msg, '예정일을 골라 주세요.', true);
    const fields = Object.fromEntries(Object.entries(nv).filter(([k, v]) => v !== cur[k]));
    if (!Object.keys(fields).length) return say(msg, '바뀐 내용이 없습니다.', true);
    if (!f.reason.trim()) return say(msg, '요청 사유를 적어 주세요. (예: 주민이 번호가 바뀌었다고 알려 줌)', true);
    await addEvent(stop, 'CORRECTION', { fields, reason: f.reason.trim().slice(0, 200) });
    ui.fix = null; toast('정정 요청을 남겼습니다. 결과 보내기 때 PC로 갑니다'); go(`#/stop/${id}`);
  }, 'primary huge');
  return h('main', {},
    h('header', { class: 'bar' }, btn('← 취소', () => { ui.fix = null; go(`#/stop/${id}`); }, 'ghost'), h('h1', { class: 'bar-title' }, `정정 요청 ${stop.seq}번`)),
    h('section', { class: 'callout info' }, h('p', {}, '바뀐 칸만 고치세요. 이 휴대폰의 목록은 그대로이고, PC 담당자가 확인해 원본을 고치면(이전 내용은 이력으로 남음) 다음 목록에 반영됩니다.')),
    h('section', { class: 'card' },
      fld('name', '이름'), fld('phone', '연락처', { type: 'tel', inputmode: 'tel', placeholder: '010-0000-0000' }), fld('address', '주소'),
      fld('spot_note', '상세 배출 위치', { placeholder: '예: 101동 분리수거장 옆' }), fld('planned_date', '수거 예정일', { type: 'date' })),
    h('section', { class: 'card' }, fld('reason', '요청 사유 (필수)', { placeholder: '예: 주민이 다음 주로 미뤄 달라고 함' })),
    h('div', { class: 'cta' }, msg, save));
}

// 현장 메모: 짧게 남기고 고치지 않는다(새 메모를 더함). 적은 글 그대로 결과 파일(PC 전용 암호화)로 PC에 전달 — 입력칸에 개인정보 금지 안내.
// 적는 중인 글은 화면을 다시 그려도(사진 저장·통화 뒤 등) 남는다: ui.memo[지점]에 두고, 남기면 비운다(메모리에만, 잠그면 core.js resetUi()가 지움).
function fieldMemo(stop, d) {
  const id = stop.request_id, source = st, route = location.hash;
  if (!memoOperations.has(source)) memoOperations.set(source, new Map());
  const operations = memoOperations.get(source);
  // 잠근 뒤에는 원문 없이 이벤트 ID로만 맞춘다(이벤트 ID는 기기에서 만든 UUID라 다른 메모와 겹치지 않음)
  const matches = (op) => source.events.some((event) => event.event_id === op.eventId && event.request_id === id && event.kind === 'FIELD_MEMO' && (op.text === undefined || event.body.text === op.text));
  for (const [eventId] of memoRecoveries) if (!source.events.some((event) => event.event_id === eventId)) memoRecoveries.delete(eventId);
  let operation = operations.get(id) || [...memoRecoveries.values()].find(matches);
  if (operation) operations.set(id, operation);
  ui.memo = ui.memo || {};
  ui.memoVersion = ui.memoVersion || {};
  const clearSubmitted = (op) => {
    if (st === source && S.isUnlocked() && ui.memo[id] === op.draft && (ui.memoVersion[id] || 0) === op.version) delete ui.memo[id];
  };
  // 잠금 해제에서 대기 암호문을 이미 복구했으면 같은 메모를 다시 남기지 않는다.
  if (operation?.failed && !operation.busy && !collectionPending()) {
    clearSubmitted(operation); operations.delete(id); memoRecoveries.delete(operation.eventId); operation = null;
  }
  const ta = h('textarea', { rows: 2, placeholder: '현장 메모 (예: 현관 앞 아님, 지하주차장 입구에 배출)', 'aria-label': '현장 메모', 'aria-describedby': 'field-memo-help' });
  const help = h('p', { class: 'small muted', id: 'field-memo-help' }, isSolo() ? '이름·연락처 등 개인정보를 적지 마세요. 메모는 적은 그대로 암호화되어 이 휴대폰과 백업 파일에 남습니다.'
    : '이름·연락처 등 개인정보를 적지 마세요. 메모는 적은 그대로 결과 파일에 암호화되어 PC로 갑니다.');
  ta.value = ui.memo[id] || '';
  ta.addEventListener('input', () => { ui.memoVersion[id] = (ui.memoVersion[id] || 0) + 1; if (ta.value) ui.memo[id] = ta.value; else delete ui.memo[id]; });
  const message = h('p', { class: 'small', role: 'status' });
  const current = () => st === source && S.isUnlocked() && box.isConnected && location.hash === route && findStop(id) === stop;
  const sync = () => {
    const busy = !!operation?.busy, failed = !!operation?.failed;
    send.disabled = busy || failed || collectionPending(); retry.hidden = !failed; retry.disabled = busy;
    send.textContent = busy ? '메모 저장 중…' : '메모 남기기';
    message.textContent = busy ? '메모를 저장하고 있습니다.' : failed ? '메모 저장 대기' : collectionPending() ? '다른 기록의 저장 대기를 먼저 해결해 주세요.' : '';
    message.className = failed ? 'small err' : 'small';
  };
  const refresh = async (returnFocus = false) => {
    if (!current()) return;
    const editing = document.activeElement === ta;
    const focusMemo = editing || document.activeElement === send || document.activeElement === retry || returnFocus && document.activeElement === document.body;
    const selection = editing ? [ta.selectionStart, ta.selectionEnd] : null;
    let navigated = false;
    const leave = () => { navigated = true; };
    addEventListener('hashchange', leave);
    try {
      await render();
      if (focusMemo && !navigated && st === source && S.isUnlocked() && location.hash === route && document.activeElement === document.body) {
        const input = document.querySelector('.memo-box textarea'); input?.focus({ preventScroll: true });
        if (selection) input?.setSelectionRange(...selection);
      }
    } finally { removeEventListener('hashchange', leave); }
  };
  const run = async (retrying) => {
    if (!current() || operation?.busy || (!retrying && (operation?.failed || collectionPending()))) return;
    if (!retrying) {
      const text = ta.value.trim().slice(0, 300); if (!text) return;
      operation = { text, draft: ta.value, version: ui.memoVersion[id] || 0, eventId: null, busy: false, failed: false };
      operations.set(id, operation);
    }
    if (!operation || retrying && !matches(operation)) return;
    const returnFocus = document.activeElement === send || document.activeElement === retry;
    const op = operation; op.busy = true; sync();
    op.promise = (async () => {
      let saved = false;
      try {
        if (op.eventId) saved = await commit();
        else {
          const before = source.seq, pending = addEvent(stop, 'FIELD_MEMO', { text: op.text });
          op.eventId = source.events.find((event) => event.seq > before && event.request_id === id && event.kind === 'FIELD_MEMO')?.event_id;
          saved = await pending;
        }
      } catch { saved = false; }
      op.busy = false; op.failed = !saved;
      if (saved) {
        clearSubmitted(op); operations.delete(id); memoRecoveries.delete(op.eventId);
      } else if (st === source && S.isUnlocked() && op.eventId) memoRecoveries.set(op.eventId, op);
      if (!current()) return;
      if (saved) toast('메모를 남겼습니다');
      await refresh(returnFocus);
    })();
    return op.promise;
  };
  const send = btn('메모 남기기', () => run(false), 'opt');
  const retry = btn('메모 저장 다시 시도', () => run(true), 'primary', { hidden: true });
  const box = h('div', { class: 'memo-box' },
    (d.memos || []).length ? h('ul', { class: 'small list' }, ...d.memos.map((m) => h('li', {}, m.text))) : null,
    ta, help, message, send, retry);
  sync();
  if (operation?.busy) operation.promise?.then(() => { setTimeout(() => { if (current()) refresh(); }, 0); });
  return box;
}

// 통화로 약속한 재방문 날짜·시간: PC에서는 그 날짜 노선 후보와 방문 시간창이 된다
function revisitForm(stop, d) {
  const id = stop.request_id;
  ui.revisit = ui.revisit || {};
  const draft = ui.revisit[id] || {};  // 고르는 중인 날짜·시간(다시 그려도 유지)
  const date = h('input', { type: 'date', value: draft.date ?? (d.appt ? d.appt.date : todayKST(1)) });
  const start = h('input', { type: 'time', value: draft.start ?? (d.appt ? d.appt.start || '' : '') });
  const end = h('input', { type: 'time', value: draft.end ?? (d.appt ? d.appt.end || '' : '') });
  for (const [k, el] of [['date', date], ['start', start], ['end', end]]) for (const t of ['input', 'change']) el.addEventListener(t, () => { ui.revisit[id] = { ...(ui.revisit[id] || {}), [k]: el.value }; });
  // 다시 그려도(사진 저장 등) 펼친 상태를 유지
  return h('details', { class: 'revisit', open: ui.openAppt === stop.request_id, ontoggle: (e) => { ui.openAppt = e.target.open ? stop.request_id : false; } },
    h('summary', {}, d.appt ? '재방문 약속 바꾸기' : '재방문 약속 기록'),
    h('div', { class: 'grid2' }, h('label', { class: 'fld' }, h('span', {}, '날짜'), date), h('div', {})),
    h('div', { class: 'grid2' }, h('label', { class: 'fld' }, h('span', {}, '부터'), start), h('label', { class: 'fld' }, h('span', {}, '까지'), end)),
    btn('약속 저장', async () => {
      if (!date.value) return toast('날짜를 골라 주세요', 'bad');
      if (start.value && end.value && start.value >= end.value) return toast('시간 범위를 확인해 주세요', 'bad');
      let saved = await addEvent(stop, 'REVISIT_APPT', { date: date.value, start: start.value || null, end: end.value || null });
      if (isSolo()) { // 단독 방식: 원본 일정도 바꾸고 이전 일정은 버전으로 남김
        const { versions = [], ...prev } = stop;
        versions.push({ req_ver: stop.req_ver, at: new Date().toISOString(), reason: '통화로 재방문 약속', snapshot: prev });
        Object.assign(stop, { versions, req_ver: stop.req_ver + 1, planned_date: date.value, eta: start.value || '', appt: start.value ? [start.value, end.value || null] : null, seq: nextSeq(date.value, stop.request_id) });
        saved = (await commit()) && saved;
      }
      ui.openAppt = false; delete ui.revisit[id]; await savedToast(saved, '재방문 약속을 저장했습니다'); render();
    }, 'primary big'));
}

// 사진 저장(거의 한 덩어리로): 줄인 사진 바이트·해시·사진 ID를 대기 항목(meta)에 먼저 만들어 두고, 다시 시도해도 같은 ID를 쓴다.

export {
  CANCEL_REQ, FIX_LABEL, arrive, evidence, feeNotice, fieldMemo, hhmm, loadGuide, openCamera, reasonSheet,
  pcManage, revisitForm, screenFix, screenStop, smsSheet, stickerCheck,
  pcInputHelp, screenPcInputHelp,
};
