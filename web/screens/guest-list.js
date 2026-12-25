import { GuestScan, LOCAL_INTAKE_PREFIX, guestListExpiry, guestUpdate, guestVisits, isGuestWork } from '../guest-list.js';
import * as S from '../store.js';
import { guestWorkControls } from './guest-work.js';
import { draftForKind, workDrafts } from '../guest-work.js';
import { fieldIntakeRoute, recordSummary, recordsRoute, retainedRecords, showRecordDirectory } from './guest-records.js';
import { destinationActions, destinationTitle, showGuestMap } from './guest-route.js';
import { nearbyPanel, sameDisposalAddress } from '../widgets.js';
import { backBtn, btn, go, h, msgBox, onLock, outbox, render, say, sheet, st, startCamera, stopCamera, tabBar, toast, todayKST } from '../core.js';

const STORE = 'guestList';
const WORK = 'guestWorkJournal';
function localIntakeGroup(day) {
  return {local_intake:true, ticket:LOCAL_INTAKE_PREFIX+day, work_date:day, entries:[], draft:null, exported:0, revision:0};
}
export async function pendingGuestRecords() {
  const groups = await S.getSecure(WORK) || [];
  return groups.reduce((count, group) => count + (group.closed ? 0 : group.entries.length + workDrafts(group).length), 0);
}
export async function guestRecordSummary() {
  return recordSummary(await S.getSecure(WORK) || [], todayKST());
}
const write = (value) => S.putSecure(STORE, value, { recoverOnFailure: false });
let pending = Promise.resolve();

// 같은 창에서 보호 기간 정리·삭제·수신이 겹치지 않게 한다. 다른 창과는 putSecure가 원본 암호문을 대조한다.
function withStore(fn) {
  const operation = pending.then(fn);
  pending = operation.then(() => {}, () => {});
  return operation;
}
async function readCurrent(today) {
  const list = await S.getSecure(STORE);
  if (list && guestListExpiry(list) < today) {
    await write(null);
    return null;
  }
  return list;
}
export function loadGuestList(today = todayKST()) {
  return withStore(() => readCurrent(today));
}
function sameIssue(a, b) {
  return !a || !b ? a === b : a.work_date === b.work_date && a.crew_id === b.crew_id &&
    a.assign_ver === b.assign_ver && a.issue_no === b.issue_no;
}
const titleOf = (list) => list.crew + ' · ' + list.work_date;
const changed = () => new Error('다른 창에서 조회 목록이 바뀌었습니다. 저장된 목록을 다시 열어 확인하세요.');
function readableError(error) {
  if (error?.code === 'STORE_CONFLICT') return changed().message;
  if (error?.name === 'QuotaExceededError') return '저장 공간이 부족합니다. 공간을 확보한 뒤 다시 저장하세요.';
  if (error instanceof SyntaxError || error instanceof TypeError) return '조회용 목록을 열지 못했습니다. PC에서 새 QR을 받아 주세요.';
  return error?.message || '목록을 저장하지 못했습니다. 다시 시도해 주세요.';
}

let leaveView = null;
let scanOnEntry = false;
let visitFromMap = null;
let requestedRecord = null;
let recordOrigin = '#/home';
export function openGuestRecords(summary = null, localDay = null) {
  recordOrigin = ['#/guest-list', '#/export'].includes(location.hash) ? location.hash : '#/home';
  requestedRecord = localDay ? {localDay} :
    summary?.drafts ? {ticket:summary.single?.ticket, id:summary.single?.id, choose:summary.drafts > 1} : null;
  go(recordsRoute);
}
export function startGuestDispatch() {
  scanOnEntry = true;
  go('#/guest-list');
}
function leaveGuest() { scanOnEntry = false; leaveView?.(); leaveView = null; }
onLock(() => { visitFromMap = null; requestedRecord = null; recordOrigin = '#/home'; leaveGuest(); });
const paperRoute = '#/guest-list/paper';
export { fieldIntakeRoute };
window.addEventListener('hashchange', () => {
  if (location.hash !== '#/guest-list') visitFromMap = null;
  if (location.hash !== recordsRoute) { requestedRecord = null; recordOrigin = '#/home'; }
  if (![paperRoute, '#/guest-list', recordsRoute, fieldIntakeRoute].includes(location.hash)) leaveGuest();
});
window.addEventListener('pagehide', () => { requestedRecord = null; recordOrigin = '#/home'; leaveGuest(); });
window.addEventListener('pageshow', (event) => {
  if (event.persisted && [paperRoute, '#/guest-list', recordsRoute, fieldIntakeRoute, '#/map', '#/map/dispatch', '#/export'].includes(location.hash)) render();
});

// 목록과 홈 지도에서 같은 방문 순서, 기록 상태, 다음 수거지를 사용한다.
function visitPlan(list, groups) {
  const work = isGuestWork(list);
  const group = work ? groups.find(g => !g.local_intake && g.ticket === list.ticket) : null;
  const bySeq = new Map((list?.stops || []).map(stop => [stop.seq, stop]));
  const visits = guestVisits(list, groups);
  const recorded = new Set([...visits].filter(([,v]) => v.entry || v.archived).map(([seq]) => seq));
  const carried = [...visits.values()].filter(v => v.group.ticket !== list.ticket).length;
  const nodes = (work && list.route) || (list?.stops || []).map(s => ({kind:'stop', seq:s.seq}));
  const nextIndex = work && !list.entry_until && !group?.closed
    ? nodes.findIndex(n => n.kind === 'stop' && !recorded.has(n.seq)) : -1;
  return {work, group, bySeq, recorded, nodes, nextIndex, carried};
}

export async function screenGuestList({sending = false, mapView = null} = {}) {
  const startFromHome = scanOnEntry;
  leaveGuest();
  const owner = st, route = location.hash;
  const paper = route === paperRoute;
  const intake = route === fieldIntakeRoute && !sending && !mapView;
  const records = route === recordsRoute && !sending && !mapView;
  const view = h('main', { class: sending ? 'with-tabs' : '' }), body = h('section', { class: records ? 'record-directory' : sending ? '' : 'card' });
  const controller = new AbortController();
  const scan = new GuestScan();
  const sameSession = () => st === owner && S.isUnlocked();
  const alive = () => !controller.signal.aborted && sameSession() && location.hash === route;
  const shown = () => alive() && view.isConnected;
  let dayTimer, saved = null, decoded = null, closeMap;
  leaveView = () => {
    controller.abort(); clearTimeout(dayTimer);
    closeMap?.();
    if (view.isConnected && body.querySelector('video')) stopCamera();
    scan.clear(); saved = null; decoded = null;
    body.replaceChildren(); view.replaceChildren();
  };
  const [stored, groups] = await withStore(async () => {
    const today = todayKST();
    const list = await readCurrent(today);
    const all = await S.getSecure(WORK) || [];
    const kept = all.filter(g => g.work_date >= today || (!g.closed && (g.entries.length || workDrafts(g).length || g.delivery)));
    if (kept.length !== all.length) await S.putSecure(WORK, kept, {recoverOnFailure:false});
    return [list, kept];
  });
  if (!alive()) return view;
  saved = stored;
  if (mapView && !saved) { leaveGuest(); return null; }
  const heading = h('h1', { class: 'bar-title' }, sending ? '결과 보내기' : records ? '현장 기록' : intake ? '현장 접수' : '배차와 현장 기록');
  const bar = h('header', {class:'bar'}, intake ? backBtn('#/guest-list') : backBtn(), heading);
  if (!mapView) view.append(bar, body);
  if (sending) view.append(tabBar('send'));
  const onNewDay = () => {
    if (shown() && saved && guestListExpiry(saved) < todayKST()) { view.replaceChildren(); render(); }
    else if (alive() && saved) scheduleDayCheck();
  };
  function scheduleDayCheck() {
    clearTimeout(dayTimer);
    const midnight = Date.parse(todayKST(1) + 'T00:00:00+09:00');
    dayTimer = setTimeout(onNewDay, Math.max(1, midnight - Date.now()));
  }
  if (saved) scheduleDayCheck();
  const confirm = async (title, text, label, cls) => shown() && (await sheet({
    title, text, choices: [{ label, value: true, cls }], signal: controller.signal,
  })) === true && shown();

  const updateWork = (ticket, change, operation = '', localDate = null) => withStore(async () => {
    if (!sameSession()) throw new Error('화면을 다시 열어 기록을 확인하세요.');
    const readSet = new Map();
    const disk = await S.getSecure(WORK, readSet) || [];
    const index = disk.findIndex(g=>g.ticket === ticket);
    const observed = groups.find(g=>g.ticket === ticket);
    const target = disk[index];
    // 전달 완료/취소는 시도 ID로 자기 예약만 처리한다. 다른 창에서 먼저 끝낼 수도 있다.
    if ((operation !== 'settle' && (target?.revision || 0) !== (observed?.revision || 0)) || target?.closed || (observed && !target))
      throw new Error('다른 창에서 현장 기록이 바뀌었습니다. 배차 화면을 다시 열어 확인하세요.');
    if (target?.delivery && !['prepare', 'settle'].includes(operation)) throw new Error('파일 전달이 진행 중입니다. 같은 결과 파일을 저장한 뒤 계속하세요.');
    // 뒤로 가면 saved는 비워진다. 저장은 이 화면을 열었을 때의 배차와 대조한다.
    const changedVisit = () => Object.assign(new Error('배차가 바뀌었습니다. 돌아간 뒤 현장 기록에서 원본과 초안을 확인하세요.'), {code:'STORE_SOURCE_CHANGED'});
    if (operation === 'save-visit' && target && (ticket === stored?.ticket ||
        [...guestVisits(stored, groups).values()].some(v => v.group.ticket === ticket))) {
      const latest = await S.getSecure(STORE, readSet);
      if (!isGuestWork(latest) || latest.ticket !== stored.ticket || guestListExpiry(latest) < todayKST())
        throw changedVisit();
    }
    let group = target;
    if (!group && localDate && ticket === LOCAL_INTAKE_PREFIX+localDate) {
      group = localIntakeGroup(localDate);
    } else if (!group) {
      const current = await S.getSecure(STORE, readSet);
      if (!current || current.ticket !== ticket || ticket.startsWith(LOCAL_INTAKE_PREFIX) || guestListExpiry(current) < todayKST()) throw changed();
      group = {ticket, return_key:current.return_key, crew:current.crew, work_date:current.work_date,
        issue_no:current.issue_no, entries:[], draft:null, exported:0, revision:0};
      if (current.entry_until) group.entry_until = current.entry_until;
    }
    if (change(group) === false) return;
    group.revision++;
    if (index < 0) disk.push(group);
    if (!sameSession()) throw new Error('화면을 다시 열어 기록을 확인하세요.');
    try { await S.putSecure(WORK, disk, {readSet, recoverOnFailure:false}); }
    catch (e) { if (e.code === 'STORE_SOURCE_CHANGED') throw changedVisit(); throw e; }
    if (observed) groups.splice(groups.indexOf(observed),1,group);
    else groups.push(group);
  });

  const expandedVisits = new Set();
  const filters = {day:'', crew:'', draftsOnly:false, expanded:new Map()};
  let focusTicket = null, focusEntry = null;
  function showRecords() {
    bar.replaceChildren(backBtn(recordOrigin), heading);
    const onRecordBack = back => bar.replaceChildren(btn('← 현장 기록', back, 'ghost back-btn'), heading);
    const controls = guestWorkControls({list:saved, groups, update:updateWork, body, active:shown, finish:showRecords, confirm, onRecordBack});
    function openDraft(group, draft) {
      focusTicket = group.ticket;
      controls.resumeDraft(group, draft);
    }
    if (requestedRecord) {
      const target = requestedRecord;
      requestedRecord = null;
      const {single, drafts} = recordSummary(groups, todayKST());
      if (target.localDay) {
        focusTicket = LOCAL_INTAKE_PREFIX+target.localDay;
        filters.expanded.set(focusTicket,true);
      }
      if (target.choose && drafts) filters.draftsOnly = true;
      if (single && single.ticket === target.ticket && single.id === target.id) {
        const group = groups.find(g => g.ticket === single.ticket);
        openDraft(group, workDrafts(group).find(d => d.id === single.id));
        requestAnimationFrame(() => { if (shown()) body.querySelector('form h2')?.focus(); });
        return;
      }
    }
    if (focusTicket && !workDrafts(groups.find(group => group.ticket === focusTicket)).length) filters.draftsOnly = false;
    const detailsFor = group => {
      const details = controls.detailsFor(group);
      details.addEventListener('click', event => {
        if (event.target.closest('button')) {
          focusTicket = group.ticket;
          focusEntry = event.target.closest('.record-collection')?.dataset.recordId ?? null;
        }
      }, {capture:true});
      return details;
    };
    showRecordDirectory(body, {groups, today:todayKST(), filters, openDraft, detailsFor, focusTicket, focusEntry});
    focusTicket = null; focusEntry = null;
  }
  function showSend() {
    const controls = guestWorkControls({list:saved, groups, update:updateWork, body, active:shown, finish:showSend, confirm, sending:true});
    const logs = controls.logs, ob = outbox();
    // 백업을 복원한 새 휴대폰처럼 기기 등록 전인데 기기 연결 방식의 기록이 남아 있으면, 등록해야 보내거나 코드를 넣을 수 있다
    // 팀에 연결되기 전에 보낸 기록은 PC 충돌함에 들어가고, 연결한 뒤 다시 보내도 중복으로 건너뛴다
    const owed = [ob.toSend ? `보낼 기록 ${ob.toSend}건` : '', ob.waiting ? `확인 대기 ${ob.waiting}건` : ''].filter(Boolean).join(' · ');
    body.replaceChildren(...(owed ? [h('section', {class:'card callout warn register-to-send'}, h('h2', {}, owed),
        h('p', {}, '이 휴대폰을 등록하고 PC에서 같은 팀에 연결한 뒤 보내세요. 결과 반영 코드도 등록한 뒤에 넣습니다.'), btn('기기 등록', () => go('#/register'), 'primary big'))] : []),
      ...logs,
      ...(logs.length || owed ? [] : [h('p', {class:'empty'}, '보낼 현장 기록이 없습니다.')]),
      ...(retainedRecords(groups, todayKST()).length ? [btn('현장 기록 보기', () => openGuestRecords(), 'big')] : []),
      btn('배차와 현장 기록', () => go('#/guest-list'), 'big'),
      ...(st.events.length || st.intakeDraft ? [btn('기존 기록 암호화 백업', () => go('#/backup'), 'big')] : []));
  }
  function showIntake() {
    const day = todayKST();
    const group = groups.find(g => !g.local_intake && g.ticket === saved?.ticket);
    const assigned = isGuestWork(saved) && !saved.entry_until && saved.work_date === day && !group?.closed && !group?.delivery;
    if (assigned) {
      guestWorkControls({list:saved, groups, update:updateWork, body, active:shown, finish:() => go('#/guest-list'), confirm}).openIntake();
      return;
    }
    const local = groups.find(g => g.local_intake && g.work_date === day) || localIntakeGroup(day);
    if (local.delivery) {
      body.replaceChildren(h('p', {}, '이 날짜의 접수 파일 저장이 중단되었습니다. 현장 기록에서 같은 파일을 다시 저장한 뒤 접수를 이어가세요.'),
        btn('현장 기록 보기', () => openGuestRecords(), 'primary big'));
      return;
    }
    const update = (ticket, change, transfer) => updateWork(ticket, change, transfer, day);
    bar.replaceChildren(backBtn('#/home'), heading);
    guestWorkControls({list:saved, groups, update, body, active:shown, finish:() => openGuestRecords(null,day), confirm}).openIntake(local);
  }
  function showList(focusSeq) {
    closeMap?.(); closeMap = null;
    scan.clear(); decoded = null;
    const message = msgBox();
    const controls = guestWorkControls({list:saved,groups,update:updateWork,body,active:shown,finish:showList,confirm});
    const {work, bySeq, group, recorded, nodes, nextIndex, carried} = visitPlan(saved, groups);
    function neighbours(stop) {
      const pairs = saved.nearby?.[stop.seq];
      const distances = Array.isArray(pairs);
      const rows = distances ? pairs.filter(([seq]) => bySeq.has(seq) && !recorded.has(seq))
          .map(([seq, metres]) => ({stop: bySeq.get(seq), metres}))
          .sort((a, b) => a.metres - b.metres || a.stop.seq - b.stop.seq) :
        saved.stops.filter(other => other.seq !== stop.seq && !recorded.has(other.seq) && sameDisposalAddress(stop, other))
          .map(other => ({stop: other}));
      return {rows: rows.slice(0, 10), distances, fromQr: true, address: stop.address, readOnly: !work || !!group?.closed,
        missing: distances && saved.stops.some(other => !recorded.has(other.seq) && !Object.hasOwn(saved.nearby, other.seq))};
    }
    function openMap(node, address, id) {
      closeMap = showGuestMap(body, node, address, { online: !!st.mapEnabled && navigator.onLine, close: () => {
        showList(); document.getElementById(id)?.focus();
      } });
    }
    function visitCard(node, index) {
      const mapId = 'guest-destination-' + index;
      if (node.kind !== 'stop') return h('li', { class: 'dispatch-waypoint' },
        h('h3', {}, destinationTitle(node)), destinationActions(node, '', openMap, mapId));
      const stop = bySeq.get(node.seq);
      const record = controls.stopControls(stop);
      const panel = h('div',{class:'dispatch-detail',id:'guest-detail-'+stop.seq,hidden:true});
      const label = stop.address || stop.dong || '주소 미입력';
      const toggle = h('button',{type:'button',class:'dispatch-address','aria-controls':panel.id,
        'aria-expanded':'false'}, h('span',{class:'sr-only'},stop.seq+'번 · '), label);
      function setExpanded(open) {
        if (open && !panel.hasChildNodes()) {
          if (stop.items.length) panel.append(h('ul',{class:'dispatch-items','aria-label':'배차 품목'},
            ...stop.items.map(item => h('li',{},[item.name,item.spec,item.qty+item.unit].filter(Boolean).join(' · ')))));
          if (work) panel.append(destinationActions(node,stop.address,openMap,mapId));
          panel.append(nearbyPanel(() => neighbours(stop), seq => view.querySelector('#guest-visit-'+seq)?.focus()));
        }
        panel.hidden = !open;
        toggle.setAttribute('aria-expanded',String(open));
        if (open) expandedVisits.add(stop.seq); else expandedVisits.delete(stop.seq);
      }
      toggle.addEventListener('click',() => setExpanded(panel.hidden));
      if (expandedVisits.has(stop.seq)) setExpanded(true);
      return h('li',{class:'card dispatch-visit'+(index===nextIndex ? ' dispatch-next' : ''),value:stop.seq},
        h('div',{class:'dispatch-row'},
          h('span',{class:'dispatch-number','aria-hidden':'true'},String(stop.seq)),
          h('div',{class:'dispatch-info'},
            h('h3',{id:'guest-visit-'+stop.seq,tabindex:'-1'},toggle),
            h('div',{class:'dispatch-meta'},
              record ? h('span',{class:'dispatch-state '+record.tone},record.status) : null,
              record?.transfer ? h('span',{},record.transfer) : null,
              index===nextIndex ? h('span',{class:'dispatch-next-label'},'다음 수거지') : null,
              stop.dong && stop.address ? h('span',{},stop.dong) : null)),
          record?.action),panel);
    }
    const next = nodes[nextIndex], beforeNext = nodes[nextIndex - 1];
    const nextId = 'guest-next-collection';
    const count = saved?.stops.filter(s => recorded.has(s.seq)).length || 0;
    const intakeLabel = work && saved.work_date === todayKST() && !saved.entry_until && !group?.closed && !group?.delivery
      ? (draftForKind(group, 'intake') ? '현장 접수 이어쓰기' : '현장 접수 추가') : '오늘 현장 접수';
    const intakeButton = btn(intakeLabel, () => go(fieldIntakeRoute), 'big intake-btn');
    const toolsHeading = h('h3',{tabindex:'-1'},work ? '현장 업무' : '배차 관리');
    const manage = h('section',{class:saved ? 'card dispatch-tools' : ''},saved ? toolsHeading : null,
      retainedRecords(groups, todayKST()).length ? btn('현장 기록 보기', () => openGuestRecords(), 'big') : null,
      controls.actions, ...controls.logs,
      btn('배차 QR 읽기', () => showScanner(), 'primary big'),
      saved ? btn('목록 지우기', clearList, 'ghost big') : null,message);
    body.replaceChildren(...(saved ? [
      h('div',{class:'dispatch-overview'},
        h('div',{class:'dispatch-header'},h('div',{},h('h2',{},saved.crew),
          h('p',{},saved.work_date+' · '+saved.assign_ver+'차 배차 · '+(saved.entry_until ? '전일 수거 결과 입력' : work ? '현장 업무' : '조회 전용'))),
          btn(work ? '업무 메뉴' : '배차 관리',() => toolsHeading.focus(),'ghost dispatch-tools-link')),
        h('div',{class:'dispatch-counts'},h('strong',{},'방문 '+saved.stops.length+'곳'),
          work ? h('span',{},'기록 '+count+'곳 · 미기록 '+(saved.stops.length-count)+'곳') : null,
          nodes.length ? btn('배차 지도', () => go('#/map/dispatch'), 'ghost dispatch-map-link') : null),
        carried ? h('p',{class:'small'},'이전 발급에서 작성한 '+carried+'곳을 이어서 표시합니다. 결과는 원래 발급별로 보냅니다.') : null,
        intakeButton, saved.entry_until ? h('p',{class:'callout info'},'실제 수거일 '+saved.work_date+'의 결과를 입력하세요. 목록은 '+saved.entry_until+'까지 열 수 있습니다.') : null),
      nodes.length ? h('ol', { class: 'stops dispatch-itinerary', 'aria-label': '방문 순서' }, ...nodes.map(visitCard)) :
        h('p', {}, '이번 배차에는 방문할 수거지가 없습니다.'),
      next && beforeNext?.kind === 'mid' ? h('p', {class:'small'}, next.seq + '번 수거 전 예정된 중간 하차 · ' + beforeNext.label) : null,
      next ? btn('다음 수거지 · ' + next.seq + '번' + (next.point ? ' 지도 보기' : ' 주소 보기'), () => {
        if (next.point) openMap(next, bySeq.get(next.seq).address, nextId);
        else view.querySelector('#guest-visit-' + next.seq)?.focus();
      }, 'big', { id: nextId }) : null,
    ].filter(Boolean) : [h('p', {}, '받은 배차 목록이 없습니다. 현장 접수는 지금 작성할 수 있습니다.'), intakeButton]),manage);
    if (focusSeq != null) view.querySelector('#guest-visit-'+focusSeq)?.focus();
    async function clearList() {
      if (!await confirm('조회 목록을 지울까요?', titleOf(saved) + ' 배차를 이 휴대폰에서 지웁니다.' + (work ? ' 저장한 현장 기록과 초안은 별도로 보관됩니다.' : ''), '지우기', 'danger')) return;
      try {
        await withStore(async () => {
          const current = await S.getSecure(STORE);
          if (!shown()) return;
          if (!sameIssue(current, saved)) throw changed();
          await write(null);
        });
        if (shown()) { toast('조회 목록을 지웠습니다'); render(); }
      } catch (e) { if (shown()) say(message, readableError(e), true); }
    }
  }
  function showScanner(fromHome = false) {
    scan.clear(); decoded = null;
    heading.textContent = '배차 QR 읽기';
    const video = h('video', { playsinline: true, muted: true, class: 'cam' });
    const preview = h('div', { class: 'guest-camera-view' }, video);
    const keyStep = h('li', {}, '1단계 · 열쇠 QR'), listStep = h('li', {}, '2단계 · 목록 QR');
    const steps = h('ol', { class: 'guest-scan-steps', 'aria-label': '배차 QR 읽는 순서' }, keyStep, listStep);
    const headline = h('strong'), hint = h('span');
    const stage = h('div', { class: 'guest-scan-stage', role: 'status', 'aria-atomic': 'true', tabindex: '-1' }, headline, hint);
    const progress = h('p', { class: 'count', role: 'status', hidden: true });
    function showStage(hasKey) {
      stage.classList.toggle('key-read', hasKey);
      (hasKey ? keyStep : listStep).removeAttribute('aria-current');
      (hasKey ? listStep : keyStep).setAttribute('aria-current', 'step');
      keyStep.classList.toggle('complete', hasKey);
      headline.textContent = hasKey ? '열쇠 읽음' : '열쇠 QR을 비추세요';
      if (paper) hint.textContent = hasKey ? '배차표의 번호 붙은 목록 QR을 모두 읽으세요.' : '담당자에게 받은 별도 쪽지의 열쇠 QR을 먼저 읽으세요.';
      else hint.textContent = hasKey ? 'PC에서 [목록 QR 표시]를 누르세요.' : 'PC에 표시된 열쇠 QR을 카메라 가운데에 맞추세요.';
    }
    const message = msgBox(), retry = btn('카메라 다시 열기', () => decoded ? save() : camera(), 'big', { hidden: true });
    const active = () => shown() && body.contains(video);
    let busy = false;
    const restart = btn('열쇠부터 다시 읽기', () => {
      if (!active() || busy) return;
      scan.clear(); decoded = null; restart.hidden = true;
      showStage(false); updateProgress(''); say(message, '');
      retry.textContent = '카메라 다시 열기';
      stage.focus(); camera();
    }, 'big', { hidden: true });
    const updateProgress = (text) => {
      if (progress.textContent !== text) {
        progress.hidden = !text;
        progress.textContent = text;
      }
    };
    const save = async () => {
      if (!active() || busy || !decoded) return;
      busy = true; retry.hidden = true;
      try {
        const current = await loadGuestList();
        if (!active()) return;
        const choice = guestUpdate(current, decoded, todayKST());
        const before = guestVisits(current,groups), after = guestVisits(decoded,groups);
        const unmatched = choice === 'save' && current?.work_date === decoded.work_date && current.crew_id === decoded.crew_id
          ? [...before].filter(([seq,v]) => after.get(seq)?.group.ticket !== v.group.ticket).length : 0;
        const warning = unmatched ? ' 기존 '+unmatched+'곳은 변경되었거나 같은 방문인지 확인할 수 없습니다. 이전 발급의 기록과 초안을 보관합니다. 다시 방문하기 전에 확인하세요.' : '';
        if (paper) {
          const kind = decoded.entry_until ? '전일 수거 결과 입력' : isGuestWork(decoded) ? '현장 업무' : '조회 전용';
          const details = titleOf(decoded) + ' · 수거 ' + decoded.stops.length + '곳 · ' + decoded.assign_ver + '차 배차 · ' + kind;
          const change = choice === 'replace' ? ' 기존 ' + titleOf(current) + ' 목록을 교체합니다. 입력한 현장 기록은 보관됩니다.' : '';
          if (!await confirm('이 배차표를 받을까요?', details + change + warning, '이 목록 받기', 'primary')) {
            if (active()) go('#/home');
            return;
          }
        } else if (unmatched && !await confirm('이전 기록을 확인하세요', titleOf(decoded) + warning, '새 배차로 열기', 'primary')) {
          if (active()) render();
          return;
        } else if (choice === 'replace' && !await confirm('조회 목록을 바꿀까요?',
          titleOf(current) + ' 목록을 지우고 ' + titleOf(decoded) + ' 목록을 저장합니다.', '바꿔서 저장', 'primary')) {
          if (active()) render();
          return;
        }
        await withStore(async () => {
          const latest = await S.getSecure(STORE);
          if (!active()) return;
          if (!sameIssue(latest, current)) throw changed();
          if (guestUpdate(latest, decoded, todayKST()) !== 'duplicate') await write(decoded);
        });
        if (active()) {
          toast(choice === 'duplicate' ? '이미 받은 배차 목록입니다' : '배차 목록을 저장했습니다');
          if (paper) go('#/guest-list'); else render();
        }
      } catch (e) {
        if (active()) {
          say(message, readableError(e), true);
          if (e.code === 'GUEST_OLD') { decoded = null; updateProgress('최신 조회용 QR을 받아 주세요'); }
          else { retry.textContent = '조회 목록 저장 다시 시도'; retry.hidden = false; }
        }
      } finally { busy = false; }
    };
    const receive = async (text) => {
      if (!active() || busy || decoded) return;
      try {
        if (paper && !text.startsWith('DGVIEW1:')) {
          if (!scan.key) throw new Error('열쇠 쪽지의 열쇠 QR부터 비춰 주세요.');
          if (!text.startsWith('DGV1.')) throw new Error('팀 목록 QR이 아닙니다. 건별 보호 QR은 등록폰의 [오늘 목록 받기]에서 읽으세요. 팀 전체를 받으려면 PC에서 [팀 목록 QR 인쇄]를 선택하세요.');
        }
        const step = scan.add(text);
        if (step.kind === 'key') {
          restart.hidden = false;
          if (!stage.classList.contains('key-read')) { showStage(true); say(message, ''); }
          if (!scan.total) updateProgress('목록 QR을 비추세요');
          return;
        }
        updateProgress('목록 QR ' + step.got + ' / ' + step.total);
        say(message, '');
        if (step.got < step.total) {
          const next = paper ? `배차표의 ${step.nextNumber}번 목록 QR을 가운데에 맞추세요.`
            : `PC에서 ${step.nextNumber}번 목록 QR을 표시하거나 [자동 재생]을 누르세요.`;
          if (hint.textContent !== next) hint.textContent = next;
          return;
        }
        busy = true; stopCamera();
        try {
          const opened = await scan.open();
          if (!active()) return;
          decoded = opened;
        } catch (e) {
          if (active()) {
            scan.clear(); showStage(false); updateProgress(''); restart.hidden = true;
            retry.textContent = 'QR 다시 읽기'; retry.hidden = false;
          }
          throw e;
        } finally { busy = false; }
        if (active()) { scan.clear(); await save(); }
      } catch (e) { if (active()) say(message, readableError(e), true); }
    };
    const camera = async () => {
      if (!active() || busy) return;
      retry.hidden = true; preview.hidden = false; say(message, '');
      try { await startCamera(video, receive, { denseQr: true }); }
      catch (e) {
        if (active()) {
          preview.hidden = true; say(message, readableError(e), true); retry.hidden = false;
        }
      }
    };
    showStage(false);
    body.classList.add('guest-scanner');
    const cancel = btn(fromHome ? '촬영 취소' : '목록으로 돌아가기', () => {
      stopCamera();
      if (fromHome) go('#/home'); else render();
    }, 'ghost big');
    body.replaceChildren(steps, stage, progress, message, retry, preview,
      h('div', { class: 'guest-scan-actions' }, restart, cancel));
    document.addEventListener('visibilitychange', () => {
      if (!document.hidden && active() && !busy && !decoded) retry.hidden = false;
    }, { signal: controller.signal });
    // 라우터가 새 화면을 붙인 뒤에만 카메라를 요청한다. 그 사이 떠난 화면은 촬영하지 않는다.
    requestAnimationFrame(() => {
      if (active()) { stage.focus(); camera(); }
    });
  }
  document.addEventListener('visibilitychange', () => {
    if (document.hidden || !shown()) return;
    if (saved && guestListExpiry(saved) < todayKST()) onNewDay();
  }, { signal: controller.signal });
  if (mapView) mapView(view, saved, visitPlan(saved, groups), seq => {
    if (!shown()) return;
    if (guestListExpiry(saved) < todayKST()) { onNewDay(); return; }
    visitFromMap = {work_date:saved.work_date, crew_id:saved.crew_id, assign_ver:saved.assign_ver, issue_no:saved.issue_no, seq};
    go('#/guest-list');
  });
  else if (sending) showSend();
  else if (records) showRecords();
  else if (intake) showIntake();
  else if (paper || (startFromHome && !saved && !groups.some(g => !g.closed && (g.entries.length || workDrafts(g).length)))) showScanner(true);
  else {
    const seq = visitFromMap && sameIssue(visitFromMap, saved) ? visitFromMap.seq : null;
    visitFromMap = null;
    if (seq != null) expandedVisits.add(seq);
    showList();
    if (seq != null) requestAnimationFrame(() => { if (shown()) view.querySelector('#guest-visit-'+seq)?.focus(); });
  }
  return view;
}
