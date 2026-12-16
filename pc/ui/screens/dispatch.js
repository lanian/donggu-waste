// PC 화면: 배정·노선
import * as NAV from '/web/nav.js';
import { api, boot, btn, chip, confirmDlg, go, grid, h, isStale, md, modal, post, reasonDlg, routeEpoch, searchbox, sessionOwner, statusChip, toast, wrap } from '../core.js';
import { kstDay, moveDay } from '../date_filters.js';
import { confirmedMapRoutes, routeMap } from './route_map.js?v=confirmed-map';

const copy = (value) => JSON.parse(JSON.stringify(value));
const mlPerM3 = 1_000_000;
const gramsPerKg = 1000;
const displayM3 = (ml) => Math.round(ml / 1000) / 1000;
const loadAmount = (m3, kg) => `${m3}m³${kg == null ? '' : ` · ${kg.toLocaleString()}kg`}`;
const requiredCrew = (request) => request.required_crew_id || boot.dongs?.find((d) => d.name === request.dong && d.depot)?.crew_id;
const roadRulesChanged = (error) => error?.data?.code === 'ROAD_RULES_CHANGED';
const clearRouteTimes = (routes) => routes.forEach((route) => {
  route.end = ''; route.lunch = null;
  route.stops.forEach((stop) => {
    stop.eta = '';
    if (stop.unload_after) stop.unload_after.eta = '';
  });
});

// 품목별 취급 표시(적재 기준표): 사람·장비가 더 필요한 것은 주의, 싣는 방법은 안내
const LOAD_TAG_CLS = { EQUIP: 'warn', TWO: 'warn', FRAGILE: 'warn', BASE: 'info', UPRIGHT: 'info', DRAIN: 'info' };
const serviceText = (stop) => stop.service_min == null ? ''
  : ` · 현장 ${stop.service_min}분${stop.extra_work_min ? ` (추가 ${stop.extra_work_min}분 포함)` : ''}`;
// 하루 물량 점검: 고른 접수 합(적재·무게·작업 시간) ↔ 고른 팀이 하루에 감당할 양, 취급 표시별 곳 수, 경고
function daySummaryCard(res) {
  const m = res.summary;
  if (!m) return null;
  const TL = res.tag_labels || {};
  return h('div', { class: 'card day-load' }, h('h2', {}, '하루 물량 점검'),
    h('p', {}, `${m.requests}건 · 적재 추정 ${m.m3}m³ / 고른 팀 ${m.auto_unloads ? '1회 적재 ' : ''}${m.cap_m3}m³${m.auto_unloads ? ' (필요할 때 중간 하차)' : m.trips_per_crew > 1 ? ` (팀마다 ${m.trips_per_crew}회 싣기, 하차 포함)` : ''}`
      + ` · 무게 추정 ${m.kg.toLocaleString()}kg${m.cap_kg ? ` / ${m.cap_kg.toLocaleString()}kg` : ''} · 현장 작업 약 ${m.work_min}분 / 근무 ${m.shift_min}분`),
    Object.keys(m.tags || {}).length ? h('p', { class: 'row' }, ...Object.entries(m.tags).map(([t, n]) => chip(`${TL[t] || t} ${n}곳`, LOAD_TAG_CLS[t] || ''))) : null,
    res.must_relaxed ? h('div', { class: 'notice warn small' }, '오늘 필수 건이 모두 들어가지 않아, 넣을 수 있는 만큼 넣고 나머지를 미배정에 "오늘 필수였지만 넣지 못함"으로 표시했습니다. 팀을 더하거나 다른 건을 미루고 다시 계산하세요.') : null,
    ...(m.warnings || []).map((w) => h('div', { class: 'notice warn small' }, w)),
    h('p', { class: 'muted small' }, '부피와 무게는 품목별 추정치입니다. 현장 작업시간에는 접수할 때 입력한 추가 시간도 포함됩니다.'));
}
// 카카오맵 웹 길찾기 링크(지점마다): 좌표와 "N번 수거지"만 담는다. 이름·주소는 넣지 않는다. (휴대폰 web/nav.js와 같은 형식)
function kakaoLink(q, n) {
  if (!q || !NAV.hasCoord(q)) return null;
  const label = NAV.navLabel(n);
  return h('a', { class: 'small maplink', href: NAV.navUrls('kakao', { lat: q.lat, lon: q.lon, label }).fallback, target: '_blank', rel: 'noopener noreferrer',
    title: `카카오맵에서 ${label}까지 길찾기 (좌표만 전달)`, 'aria-label': `${label} 카카오맵 길찾기` }, ' 카카오맵');
}

function assignmentReviewBody(res) {
  const issues = (res.unassigned || []).map((item) => {
    const q = res.requests[item.request_id];
    return h('li', {}, q ? `${q.receipt_no} ${q.name} · ` : '', item.reason);
  });
  return [
    res.matrix_source ? h('p', { class: 'muted small' }, res.matrix_note || (res.matrix_source === 'ESTIMATE' ? '추정 이동시간' : res.matrix_source)) : null,
    ...[...(res.route_blockers || []), ...(res.route_issues || [])].map((issue) =>
      h('p', { class: 'notice warn', role: 'alert' }, `${issue.crew_name} · ${issue.message}`)),
    issues.length ? h('ul', { class: 'notice warn', 'aria-label': '노선 검토 사항' }, ...issues) : null,
    ...res.routes.map((rt) => h('section', { class: 'card' }, h('h3', {}, rt.crew_name),
      rt.stops.length || rt.final_unload ? [
        h('p', { class: 'small' }, `${rt.depot?.label || '설정 출발지'} · ${rt.start} 출발 · 이동 ${rt.drive_min}분 · ${rt.end} ${res.end_site?.label || rt.garage?.label || '복귀'}`),
        rt.initial_load ? h('p', { class: 'small muted' }, `입력한 현재 적재 ${loadAmount(rt.initial_load.volume_m3,
          rt.capacity_kg || rt.initial_load.weight_kg ? rt.initial_load.weight_kg : null)}`) : null,
        rt.stops.length ? h('ol', {}, ...rt.stops.map((stop) => {
          const q = res.requests[stop.request_id];
          const u = stop.unload_after;
          return h('li', {}, `${stop.eta} · ${q.receipt_no} ${q.name}${q.spot_note ? ' · ' + q.spot_note : ''}${serviceText(stop)} · 누적 적재 ${stop.load_m3}m³${stop.load_kg != null ? ` / ${stop.load_kg.toLocaleString()}kg` : ''}`,
            u ? h('div', { class: 'small muted' }, `${u.eta} ${u.label} · ${u.final ? '최종 하차' : res.final_unload_return ? '중간 하차' : '하차'} ${loadAmount(u.volume_m3, stop.unload_kg)} · ${u.minutes}분${u.final ? ' · 이후 차고지 복귀' : ''}`) : null);
        })) : h('p', {}, `${rt.final_unload.eta} ${rt.final_unload.label} · 최종 하차 ${loadAmount(rt.final_unload.volume_m3, rt.final_unload.weight_kg)} · ${rt.final_unload.minutes}분 · 이후 차고지 복귀`),
      ] : h('p', { class: 'muted' }, '변경 후 남은 방문 없음'))),
    res.routes.some((route) => route.stops.length && !route.initial_load) ? h('p', { class: 'muted small' }, '현재 차량 정보가 없는 팀은 설정 출발지와 빈 차량을 기준으로 계산했습니다.') : null,
  ].filter(Boolean);
}

let dispatchViewSeq = 0;
async function screenDispatch() {
  const owner = sessionOwner();
  if (screenDispatch.owner !== owner) { screenDispatch.s = { date: screenDispatch.s?.date || boot.today, crews: new Set(), seen: new Set(), plan: null }; screenDispatch.owner = owner; }
  const myView = ++dispatchViewSeq, myRoute = routeEpoch, myHash = location.hash;
  let view, requestSeq = 0;
  let planMap, confirmedMap, mapRequest;
  let confirmedDate, summaryReady = false, confirmedView = {};
  const s = (screenDispatch.s ||= { date: boot.today, crews: new Set(), seen: new Set(), plan: null });
  const date = h('input', { type: 'date', id: 'dp-date', value: s.date });
  const crews = boot.crews.filter((c) => c.active);
  crews.forEach((c) => { if (!s.seen.has(c.id)) { s.seen.add(c.id); s.crews.add(c.id); } });  // 새로 만든 팀은 자동으로 포함
  const selectedCrews = () => [...s.crews].filter((id) => crews.some((c) => c.id === id));
  const crewKey = (ids = []) => JSON.stringify([...ids].sort());
  const current = () => owner === sessionOwner() && view?.isConnected && myView === dispatchViewSeq && myRoute === routeEpoch && location.hash === myHash;
  const beginRequest = () => ({ seq: ++requestSeq, date: date.value, crewIds: selectedCrews() });
  const requestCurrent = (request) => current() && request.seq === requestSeq && request.date === date.value && crewKey(request.crewIds) === crewKey(selectedCrews());
  const calcBtn = btn('노선 계산', null, 'primary');
  const crewHint = h('span', { class: 'muted small' }), crewCount = h('span', { class: 'muted small' });
  let crewChoiceDate = null;
  const syncCalc = () => {
    const n = selectedCrews().length;
    calcBtn.disabled = n === 0; crewHint.textContent = n ? '' : '팀을 하나 이상 고르세요.';
    crewCount.textContent = `선택 ${n}팀`;
  };
  const crewBox = h('div', { class: 'row crewpick' }, ...crews.map((c) => h('label', { class: 'row' }, h('input', { type: 'checkbox', checked: s.crews.has(c.id), onchange: (e) => { crewChoiceDate = date.value; e.target.checked ? s.crews.add(c.id) : s.crews.delete(c.id); requestSeq++; s.edit = null; syncCalc(); draw(); } }),
    `${c.name} (${c.capacity_m3}m³${c.capacity_kg ? ` · ${Number(c.capacity_kg).toLocaleString()}kg` : ''}, ${c.shift_start}~${c.shift_end}${c.device_id ? '' : ', 현장 업무 QR 사용'})`)), crewHint);
  const msg = h('p', { class: 'msg' });
  const crewOptions = h('details', { class: 'dispatch-team-settings', open: true },
    h('summary', { onclick: () => { crewChoiceDate = date.value; } }, '계산할 수거팀 ', crewCount), crewBox);
  const revealCrewOptions = () => { crewChoiceDate = date.value; crewOptions.open = true; };
  const planMsg = h('p', { class: 'msg' });
  const progress = h('nav', { class: 'dispatch-steps', 'aria-label': '배정 진행 단계' }, ...['대상 확인', '노선 조정', '배정 확정'].map((label, i) => h('span', {}, h('b', {}, i + 1), label)));
  const showStage = (active) => [...progress.children].forEach((step, i) => { step.classList.toggle('on', i === active); if (i === active) step.setAttribute('aria-current', 'step'); else step.removeAttribute('aria-current'); });
  const quality = h('select', { 'aria-label': '자동 계산 정밀도', onchange: (e) => { s.quality = +e.target.value; } },
    h('option', { value: 5, selected: s.quality !== 20 }, '빠른 추천'), h('option', { value: 20, selected: s.quality === 20 }, '정밀 추천'));
  const out = h('section', { role: 'region', 'aria-label': '노선 조정안' });
  const confirmedBody = h('div');
  const confirmedSummary = h('p', { role: 'status', class: 'small' });
  const confirmedPanel = h('section', { class: 'card mapcard', id: 'dispatch-confirmed-map', 'aria-label': '확정 배차 지도', hidden: true },
    h('div', { class: 'panel-h' }, h('h2', {}, '확정 배차 지도')), confirmedBody);
  const confirmedToggle = btn('확정 배차 지도 보기', () => {
    const show = confirmedPanel.hidden;
    confirmedPanel.hidden = !show;
    confirmedToggle.textContent = show ? '확정 배차 지도 닫기' : '확정 배차 지도 보기';
    confirmedToggle.setAttribute('aria-expanded', String(show));
    if (show) loadConfirmedMap();
    else {
      clearConfirmedMap();
      confirmedBody.replaceChildren();
      if (!summaryReady) loadConfirmedMap();
    }
  }, '', { 'aria-controls': confirmedPanel.id, 'aria-expanded': 'false' });

  function clearConfirmedMap() {
    mapRequest?.abort();
    mapRequest = null;
    confirmedMap?.dispose();
    confirmedMap = null;
  }

  async function loadConfirmedMap() {
    clearConfirmedMap();
    const day = date.value;
    if (confirmedDate !== day) { confirmedDate = day; summaryReady = false; confirmedView = {}; }
    if (!day) {
      confirmedSummary.textContent = '수거일을 선택하세요.';
      confirmedBody.replaceChildren(h('p', { class: 'muted' }, '수거일을 선택하세요.'));
      return;
    }
    const withMap = !confirmedPanel.hidden;
    const request = new AbortController();
    mapRequest = request;
    const latest = () => current() && date.value === day && mapRequest === request;
    const onscreen = () => latest() && !confirmedPanel.hidden;
    if (!summaryReady) confirmedSummary.textContent = `${day} · 확정 배차를 불러오는 중입니다.`;
    confirmedBody.replaceChildren(h('p', { role: 'status' }, '확정 배차를 불러오는 중입니다.'));
    try {
      const mode = withMap ? { route_map: 1 } : { for_send: 1 };
      const batches = await api('batches?' + new URLSearchParams({ date: day, ...mode }), {
        signal: request.signal, timeoutMs: 10_000, _prefsOwner: owner,
      });
      if (!latest()) return;
      const available = withMap ? confirmedMapRoutes(batches) : batches.filter((batch) => batch.status === 'ACTIVE')
        .map((batch) => ({ name: batch.crew_name, stops: batch.stops, finalUnload: batch.final_unload }));
      const routes = available.filter((rt) => rt.stops.length || rt.finalUnload);
      if (crewChoiceDate !== day) {
        crewOptions.open = !routes.length || s.plan?.date === day || s.edit?.date === day;
        crewChoiceDate = day;
      }
      const n = routes.reduce((sum, route) => sum + route.stops.length, 0);
      const teams = routes.map((rt) => `${rt.name} ${rt.stops.length ? rt.stops.length + '건' : '최종 하차'}`);
      confirmedSummary.textContent = routes.length
        ? `${day} · ${routes.length}팀 · 수거 ${n}건 (${teams.join(', ')})`
        : `${day} · 확정된 배정이 없습니다.`;
      summaryReady = true;
      if (!withMap || !onscreen()) return;
      if (!routes.length) {
        confirmedBody.replaceChildren(h('p', { class: 'muted', role: 'status' }, '선택한 날짜에 확정된 배정이 없습니다.'));
        return;
      }
      confirmedMap = routeMap({ routes, depot: boot.settings.depot, view: confirmedView, boxClass: 'dash-map', isCurrent: onscreen });
      confirmedBody.replaceChildren(confirmedMap.element);
    } catch (error) {
      if (latest()) {
        summaryReady = false;
        confirmedSummary.textContent = `${day} · 확정 배차를 확인하지 못했습니다. ${error.message}`;
      }
      if (onscreen()) confirmedBody.replaceChildren(h('p', { class: 'err', role: 'alert' }, error.message),
        btn('지도 다시 불러오기', loadConfirmedMap, 'small'));
    }
  }

  const calc = wrap(async (_event, retryOsrm = false) => {
    if (!current()) return;
    revealCrewOptions();
    if (s.plan?.adjusted && !(await confirmDlg('자동 추천 다시 계산', '현재 조정안을 새 자동 추천으로 바꿉니다. 직접 정한 순서를 유지하려면 순서 유지 재계산을 사용하세요.', { ok: '자동 추천 다시 계산' }))) return;
    if (!current()) return;
    const request = beginRequest();
    s.date = request.date; calcBtn.disabled = true;
    out.replaceChildren(h('div', { class: 'card loading', 'aria-busy': 'true' }, '노선을 계산하는 중입니다 (몇 초 걸립니다)'));
    let res;
    try { res = await post('route', { date: request.date, crew_ids: request.crewIds, time_limit: +quality.value, ...(retryOsrm ? { retry_osrm: true } : {}) }); }
    catch (error) { if (requestCurrent(request)) { draw(); throw error; } return; }
    finally { if (current()) syncCalc(); }
    if (!requestCurrent(request)) return;
    s.edit = null;
    s.plan = { date: request.date, crewIds: request.crewIds, res, routes: copy(res.routes), unassigned: copy(res.unassigned), history: [], revision: 0 };
    draw();
  }, msg);
  calcBtn.addEventListener('click', async (event) => { await calc(event); if (current()) syncCalc(); }); syncCalc();
  // 날짜를 바꾸면 이전 계산 결과는 그 날짜 것이므로 확정하지 못하게(다시 계산하거나 현재 배정을 불러오게)
  date.addEventListener('change', () => {
    requestSeq++; s.date = date.value; if (s.edit) { s.edit = null; }
    draw();
    loadConfirmedMap();
  });
  const reviewPlan = wrap(async (_event, retryOsrm = false) => {
    const p = s.plan;
    if (!current() || !p || p.busy || p.date !== date.value || crewKey(p.crewIds) !== crewKey(selectedCrews())) return;
    msg.replaceChildren(); msg.className = 'msg';
    const request = beginRequest(), revision = p.revision;
    const valid = () => requestCurrent(request) && s.plan === p && p.revision === revision;
    p.busy = true; draw();
    try {
      const fixedPlan = Object.fromEntries(p.routes.map((route) => [route.crew_id, route.stops.map((stop) => stop.request_id)]));
      const res = await post('route', { date: p.date, crew_ids: p.crewIds, time_limit: +quality.value,
        request_ids: Object.keys(p.res.requests), depot_basis: p.res.depot_basis, ...(retryOsrm ? { retry_osrm: true } : {}),
        fixed_plan: fixedPlan });
      if (!valid()) return;
      if (res.infeasible) {
        const planned = new Set(Object.values(fixedPlan).flat());
        const issues = (res.unassigned || []).filter((item) => planned.has(item.request_id) && item.reason)
          .map((item) => [p.res.requests[item.request_id]?.receipt_no, item.reason].filter(Boolean).join(' '));
        const note = res.matrix_info?.unreachable_pairs ? res.matrix_note?.replace('로컬 OSRM', 'PC 안의 도로 자료') : '';
        throw new Error([note, ...issues].filter(Boolean).join(' · ') || '현재 순서와 팀으로 배정 조건을 만족하지 못했습니다. 순서와 팀을 확인하고 다시 계산하세요.');
      }
      const reasons = new Map(p.unassigned.map((u) => [u.request_id, u]));
      p.routes = copy(res.routes); p.unassigned = res.unassigned.map((u) => reasons.get(u.request_id) || u);
      p.res = res; p.needsReview = false; p.roadRulesChanged = false;
      toast('조정한 순서로 시간·적재를 다시 확인했습니다.');
    } catch (error) {
      if (valid()) {
        if (roadRulesChanged(error)) flagRoadReview(p);
        else { p.needsReview = true; clearRouteTimes(p.routes); }
        throw error;
      }
    }
    finally { p.busy = false; if (current() && s.plan === p) draw(); }
  }, planMsg);

  function flagRoadReview(plan) {
    plan.roadRulesChanged = plan.needsReview = true;
    clearRouteTimes(plan.routes);
    for (const previous of plan.history) {
      previous.needsReview = true;
      clearRouteTimes(previous.routes);
    }
  }
  // 확정 배정 변경은 검토와 저장을 나눈다. 기존 방문과 갱신본은 확정할 때까지 유지한다.
  const loadCurrent = wrap(async () => {
    if (!current()) return;
    revealCrewOptions();
    if (s.plan?.adjusted && !(await confirmDlg('확정 배정 불러오기', '현재 조정안을 닫고 확정 배정 화면을 엽니다. 계속할까요?', { ok: '확정 배정 불러오기' }))) return;
    if (!current()) return;
    const request = beginRequest();
    s.date = request.date;
    out.replaceChildren(h('div', { class: 'card loading', 'aria-busy': 'true' }, '확정된 배정을 불러오는 중입니다'));
    let cur, bs, cand;
    try {
      [cur, bs, cand] = await Promise.all([api('assign/current?date=' + request.date), api('batches?date=' + request.date),
        api('requests?' + new URLSearchParams({ date_field: 'planned', date_from: request.date, date_to: request.date, status: '', quick: 'UNASSIGNED', size: 200, page: 1 }))]);
      for (let page = 2; page <= cand.pages && requestCurrent(request); page++) {
        const next = await api('requests?' + new URLSearchParams({ date_field: 'planned', date_from: request.date, date_to: request.date, status: '', quick: 'UNASSIGNED', size: 200, page }));
        cand.rows.push(...next.rows);
      }
    } catch (error) { if (requestCurrent(request)) { draw(); throw error; } return; }
    if (!requestCurrent(request)) return;
    const names = {}, received = {}, sent = {};
    bs.filter((b) => b.status === 'ACTIVE').forEach((b) => { b.stops.forEach((x) => { names[x.request_id] = x; }); sent[b.crew_id] = !!b.bundles[0]; received[b.crew_id] = !!(b.bundles[0] && b.bundles[0].receipt_confirmed_at); });
    s.plan = null;
    const activeIds = new Set(cur.map((r) => r.batch_id));
    const resend = Object.fromEntries(Object.entries(s.edit?.resend || {}).filter(([, bid]) => activeIds.has(bid)));
    s.edit = { date: request.date, cur, names, received, sent, cand: [...new Map(cand.rows.map((row) => [row.id, row])).values()],
      reason: s.edit?.reason || '', startAfter: s.edit?.startAfter || '', searches: s.edit?.searches || {},
      liveInputs: s.edit?.liveInputs || {}, resend };
    drawEdit();
  }, msg);
  const drawEdit = () => {
    showStage(1);
    planMap?.dispose();
    planMap = null;
    const E = s.edit;
    const editSeq = requestSeq;
    const editCurrent = () => current() && s.edit === E && E.date === date.value && editSeq === requestSeq;
    const vers = Object.fromEntries(E.cur.map((b) => [b.crew_id, b.assign_ver]));
    const crewName = (cid) => (crews.find((c) => c.id === cid) || boot.crews.find((c) => c.id === cid) || { name: cid }).name;
    const editMsg = h('p', { class: 'msg', 'aria-live': 'polite' });
    const staleBox = h('div');
    let editBusy = false;
    const liveEditors = new Map();
    const why = h('input', { placeholder: '수정 사유 (선택, 예: 주민 요청으로 추가)', value: E.reason, class: 'w-l', 'aria-label': '배정 수정 사유', oninput: (e) => { E.reason = e.target.value; } });
    const start = h('input', { type: 'time', value: E.startAfter, oninput: (e) => { E.startAfter = e.target.value; } });
    const markStale = () => {
      E.stale = true;
      const reload = btn('다시 불러오기', loadCurrent, 'small primary');
      staleBox.replaceChildren(h('div', { class: 'notice bad', role: 'alert' }, '배정이나 계산 자료가 바뀌었습니다. 현재 배정을 다시 불러와 확인하세요. ', reload));
      reload.focus();
    };
    const op = (body, touched) => wrap(async () => {
      if (!editCurrent() || editBusy || E.stale) return;
      editBusy = true;
      const assign_ver = Object.fromEntries(touched.map((c) => [c, vers[c] ?? 0]));
      const expected_order = Object.fromEntries(touched.map((cid) => [cid, (E.cur.find((r) => r.crew_id === cid)?.stops || []).map((s0) => s0.request_id)]));
      editMsg.textContent = '변경 팀의 남은 노선을 계산하는 중입니다…';
      try {
        const live_state = {};
        for (const cid of touched) {
          const fields = liveEditors.get(cid);
          if (!Object.values(fields).some((field) => field.value !== '' || field.validity.badInput)) continue;
          const wrong = Object.values(fields).find((field) => !field.validity.valid);
          if (wrong) { wrong.focus(); throw new Error(`${crewName(cid)}의 현재 위치와 적재량을 입력 범위에 맞춰 주세요.`); }
          if (fields.lat.value === '' || fields.lon.value === '') {
            (fields.lat.value === '' ? fields.lat : fields.lon).focus();
            throw new Error(`${crewName(cid)}의 현재 위도와 경도를 모두 입력하세요.`);
          }
          live_state[cid] = Object.fromEntries(Object.entries(fields).map(([key, field]) => [key, Number(field.value)]));
        }
        if ((body.recalculate || Object.keys(live_state).length) && !start.value) {
          start.focus();
          throw new Error('재계산 시작 시각을 입력하세요.');
        }
        const vehicleFields = () => JSON.stringify([start.value, ...touched.flatMap((cid) =>
          Object.values(liveEditors.get(cid)).map((field) => [field.value, field.validity.badInput]))]);
        const fieldsAtRequest = vehicleFields();
        const vehicleChanged = () => vehicleFields() !== fieldsAtRequest;
        const reviewAgain = () => { editMsg.textContent = '차량 정보나 시작 시각이 바뀌었습니다. 같은 동작을 다시 선택해 검토하세요.'; };
        const res = await api('route', { method: 'POST', _prefsOwner: owner, body: {
          date: E.date, time_limit: +quality.value, assignment_change: { ...body, assign_ver, expected_order, start_after: start.value, live_state },
        } });
        if (!editCurrent()) return;
        if (vehicleChanged()) { reviewAgain(); return; }
        editMsg.textContent = '';
        const title = '배정 변경 검토';
        if (!res.review_basis) { await modal({ title, body: assignmentReviewBody(res), ok: '닫기', cancel: null, wide: true }); return; }
        let staleError;
        const saved = await modal({ title, body: assignmentReviewBody(res), ok: '변경 배정 확정', wide: true,
          onOk: async () => {
            if (!editCurrent()) return null;
            if (vehicleChanged()) { reviewAgain(); return null; }
            try {
              return await api('assign/edit', { method: 'POST', _prefsOwner: owner,
                body: { date: E.date, review_basis: res.review_basis, reason: why.value } });
            } catch (error) {
              if (isStale(error)) { staleError = error; return null; }
              throw error;
            }
          } });
        if (!editCurrent()) return;
        if (staleError) {
          if (roadRulesChanged(staleError)) editMsg.textContent = '도로 통행 정보가 바뀌었습니다. 같은 변경 동작을 다시 선택해 노선을 검토하세요.';
          else markStale();
          return;
        }
        if (saved) {
          if (!vehicleChanged()) touched.forEach((cid) => { delete E.liveInputs[cid]; });
          saved.batches.forEach((batch) => { E.resend[batch.crew_id] = batch.batch_id; });
          toast(`변경 배정을 확정했습니다. ${saved.resend_needed.map(crewName).join(', ')} 목록을 다시 보내세요.`);
          loadConfirmedMap();
          await loadCurrent();
        }
      } catch (error) {
        if (!editCurrent()) return;
        if (roadRulesChanged(error)) editMsg.textContent = '도로 통행 정보가 바뀌었습니다. 같은 변경 동작을 다시 선택해 노선을 검토하세요.';
        else if (isStale(error)) markStale();
        else throw error;
      } finally {
        editBusy = false;
        if (editMsg.textContent === '변경 팀의 남은 노선을 계산하는 중입니다…') editMsg.textContent = '';
      }
    }, editMsg);
    const R = E.names;
    const label = (x) => { const n = R[x.request_id]; return n ? `${n.name} · ${n.address}` : x.receipt_no; };
    const cols = crews.map((c, ci) => {
      const b = E.cur.find((x) => x.crew_id === c.id);
      const stops = b ? b.stops : [];
      const order = stops.map((x) => x.request_id);
      const swap = (i, d) => { const o = [...order]; [o[i], o[i + d]] = [o[i + d], o[i]]; return op({ op: 'reorder', crew_id: c.id, order: o }, [c.id]); };
      const live = (E.liveInputs[c.id] ||= {});
      const fields = {};
      const liveField = (key, name, min, max, step, disabled = false) => {
        const input = h('input', { type: 'number', min, max, step, disabled, value: live[key] || '', class: key === 'lat' || key === 'lon' ? 'w-s' : 'w-xs',
          'aria-label': `${c.name} ${name}`, oninput: (e) => { live[key] = e.target.value; } });
        fields[key] = input;
        return h('label', { class: 'f inline' }, name, input);
      };
      const vehicle = h('details', { open: Object.values(live).some(Boolean) }, h('summary', {}, '현재 위치·적재량'),
        h('p', { class: 'small muted' }, `현재 위도·경도를 모두 입력하세요. 적재량을 비우면 0으로 계산합니다.${c.capacity_kg ? '' : ' 중량은 차량 설정에서 최대 적재 중량을 지정하면 입력할 수 있습니다.'}`),
        h('div', { class: 'row' }, liveField('lat', '현재 위도', 33, 39, 'any'), liveField('lon', '현재 경도', 124, 132, 'any'),
          liveField('volume_m3', '현재 적재 부피(m³)', 0, c.capacity_m3, '.01'), liveField('weight_kg', '현재 적재 중량(kg)', 0, c.capacity_kg || 0, 1, !c.capacity_kg),
          btn('차량 정보 지우기', () => { Object.entries(fields).forEach(([k, field]) => { live[k] = field.value = ''; }); }, 'small')));
      liveEditors.set(c.id, fields);
      const pick = h('select', { class: 'small', 'aria-label': `${c.name}에 넣을 접수` });
      const query = h('input', { type: 'search', 'aria-label': `${c.name} 미배정 접수 찾기`, placeholder: '미배정 접수번호 · 이름 · 주소', value: E.searches[c.id] || '', oninput: (e) => { E.searches[c.id] = e.target.value; drawCandidates(); } });
      const drawCandidates = () => {
        const text = query.value.trim().toLowerCase(), selected = pick.value;
        const rows = E.cand.filter((q) => !text || [q.receipt_no, q.name, q.address, q.dong].join(' ').toLowerCase().includes(text));
        pick.replaceChildren(h('option', { value: '' }, rows.length ? `넣을 접수 고르기 (${rows.length}건)` : '조건에 맞는 미배정 접수 없음'),
          ...rows.map((q) => h('option', { value: q.id, selected: q.id === selected, disabled: !!requiredCrew(q) && requiredCrew(q) !== c.id }, `${q.receipt_no.replace(/^DG-\d{4}/, '')} ${q.name} · ${q.address}${q.lat == null ? ' (위치 없음)' : ''}`)));
      };
      drawCandidates();
      const pos = h('input', { type: 'number', min: 1, placeholder: '끝', class: 'w-xs', 'aria-label': `${c.name} 넣을 위치(비우면 끝)` });
      return h('div', { class: `card route c${(ci % 4) + 1}` }, h('h2', {}, h('span', { class: 'swatch', 'aria-hidden': 'true' }), `${c.name} · ${stops.length}곳 `,
          b ? chip(`갱신본 ${b.assign_ver}`) : chip('배정 없음', 'neutral'), E.received[c.id] ? chip('휴대폰 수신함', 'info') : E.sent[c.id] ? chip('QR 표시함') : null),
        E.received[c.id] ? h('div', { class: 'notice warn small' }, '이미 휴대폰이 받은 목록입니다. 고치면 수거팀이 QR을 다시 받아야 합니다. 급하면 전화로 먼저 알리세요.') : null,
        vehicle,
        b?.final_unload ? h('p', { class: 'notice info small' }, `${b.final_unload.eta} ${b.final_unload.label} · 최종 하차 후 차고지 복귀`) : null,
        b ? btn('남은 노선 재계산', op({ op: 'reorder', crew_id: c.id, order, recalculate: true }, [c.id]), 'small', { 'aria-label': `${c.name} 남은 노선 재계산` }) : null,
        ...stops.map((x, i) => h('div', { class: 'stopline' }, h('span', { class: 's' }, i + 1),
          h('span', { class: 't' }, label(x), h('br'), h('span', { class: 'muted' }, `${x.receipt_no}${x.eta ? ' · 도착 ' + x.eta : ''}${x.dong ? ' · ' + x.dong : ''}`), ' ', statusChip(x.status), x.unload_after ? chip(x.unload_after.final ? '최종 하차 후 복귀' : '뒤에 하차') : null),
          h('span', { class: 'ctl' }, btn('▲', swap(i, -1), 'small', { 'aria-label': `${c.name} ${i + 1}번 위로`, disabled: i === 0 }), btn('▼', swap(i, 1), 'small', { 'aria-label': `${c.name} ${i + 1}번 아래로`, disabled: i === stops.length - 1 }),
            crews.length > 1 ? h('select', { class: 'small', 'aria-label': `${i + 1}번 다른 팀으로 옮기기`, onchange: (e) => {
              const to = e.target.value;
              e.target.value = '';
              if (to) op({ op: 'move', request_id: x.request_id, to_crew_id: to }, [c.id, to])();
            } },
              h('option', { value: '' }, '옮기기…'), ...crews.filter((o) => o.id !== c.id).map((o) => h('option', { value: o.id }, o.name))) : null,
            btn('빼기', op({ op: 'remove', request_id: x.request_id }, [c.id]), 'small danger', { 'aria-label': `${c.name} ${i + 1}번 빼기` })))),
        query, h('div', { class: 'row insert-row' }, pick, pos, btn('넣기', (e) => { if (!pick.value) { toast('넣을 접수를 고르세요', true); return; } op({ op: 'insert', crew_id: c.id, request_id: pick.value, position: pos.value || null }, [c.id])(e); }, 'small primary', { 'aria-label': `${c.name}에 넣기` })));
    });
    const revised = Object.values(E.resend);
    out.replaceChildren(h('div', { class: 'notice info edit-mode' }, h('strong', {}, `${md(E.date)} 확정 배정 부분 수정 `), '접수를 추가·제외하거나 순서·팀을 바꾸면 변경 팀의 남은 노선을 검토할 수 있습니다. ',
        btn('수정 끝내기', () => { s.edit = null; draw(); }, 'small')),
      ...(revised.length ? [h('p', { class: 'notice' }, h('a', { href: `#/send/${revised.map(encodeURIComponent).join(',')}?date=${E.date}` }, '변경 팀 목록 전송 →'))] : []),
      staleBox, h('div', { class: 'row' }, h('label', { class: 'f inline' }, '재계산 시작 시각 (선택)', start), why, editMsg),
      E.cur.length || E.cand.length ? h('div', { class: 'cols edit-cols' }, ...cols) : h('div', { class: 'card empty-state' }, h('p', { class: 'muted' }, `${md(E.date)}에 확정된 배정이 없습니다. [노선 계산]으로 먼저 확정하세요.`)));
  };
  const draw = () => {
    showStage(!s.plan ? 0 : s.plan.needsReview ? 1 : 2);
    if (s.edit && s.edit.date === date.value) return drawEdit();
    planMap?.dispose();
    planMap = null;
    const p = s.plan;
    if (!p) { out.replaceChildren(h('div', { class: 'card empty-state' }, h('p', { class: 'muted' }, '날짜와 팀을 고르고 [노선 계산]을 누르세요. 결과는 추천안이며 순서를 바꿔 확정할 수 있습니다.'))); return; }
    const R = p.res.requests;
    const finalReturn = p.res.final_unload_return;
    const map = planMap = routeMap({
      routes: p.routes.map((rt) => ({
        id: rt.crew_id, name: rt.crew_name, depot: rt.depot, end: rt.stops.length ? p.res.end_site || rt.garage || rt.depot || boot.settings.depot : null,
        estimatedLegs: p.needsReview ? [] : rt.estimated_legs,
        stops: rt.stops.map((stop, i) => {
          const finalUnload = stop.unload_after?.final || (finalReturn && rt.unloadStale && i === rt.stops.length - 1);
          return { ...R[stop.request_id], request_id: stop.request_id, eta: stop.eta,
            status: '배정 예정', via: (stop.unload_after || finalUnload) && p.res.unload_site, final_unload: finalUnload };
        }),
      })),
      depot: boot.settings.depot, unassigned: p.unassigned.map((stop) => ({ ...R[stop.request_id], ...stop })),
      view: (p.mapView ||= {}), isCurrent: () => current() && s.plan === p,
    });
    const TL = p.res.tag_labels || {};
    const tagChips = (x) => (x.tags || []).map((t) => chip(TL[t] || t, LOAD_TAG_CLS[t] || ''));
    const loadTxt = (x) => x.load_m3 == null ? '' : ` · 누적 적재(추정) ${loadAmount(x.load_m3, x.load_kg)}`;
    // 누적 적재(추정)는 화면에서 다시 셈: 손으로 순서·팀을 바꾸거나 미배정에서 넣어도 바로 맞게, 차량 용량을 넘는 곳 표시
    p.routes.forEach((rt) => {
      let ml = Math.round((rt.initial_load?.volume_m3 || 0) * mlPerM3);
      let grams = Math.round((rt.initial_load?.weight_kg || 0) * gramsPerKg);
      rt.overAt = null;
      rt.stops.forEach((x, i) => {
        const q = R[x.request_id] || {};
        ml += q.volume_ml ?? Math.round((q.m3 || 0) * mlPerM3);
        grams += Math.round((q.kg || 0) * gramsPerKg);
        x.load_m3 = displayM3(ml);
        x.load_kg = grams / gramsPerKg;
        if (!x.tags) x.tags = q.tags || [];
        x.over = ml / mlPerM3 > (rt.capacity_m3 ?? 8) || (!!rt.capacity_kg && x.load_kg > rt.capacity_kg);
        if (x.over && rt.overAt == null) rt.overAt = i;
        if (x.unload_after) {
          x.unload_after.volume_m3 = x.load_m3;
          x.unload_kg = x.load_kg;
          ml = 0;
          grams = 0;
        }
      });
      rt.end_load_m3 = rt.final_unload ? 0 : displayM3(ml);
      rt.end_load_kg = rt.final_unload ? 0 : grams / gramsPerKg;
    });
    const remember = () => {
      if (p.busy) return false;
      p.history ||= []; p.history.push(copy({ routes: p.routes, unassigned: p.unassigned, adjusted: !!p.adjusted, needsReview: !!p.needsReview })); if (p.history.length > 20) p.history.shift();
      p.revision = (p.revision || 0) + 1; p.adjusted = true; p.needsReview = true;
      return true;
    };
    const clearTimes = () => clearRouteTimes(p.routes);
    const clearUnload = (ri) => {
      const route = p.routes[ri];
      if (finalReturn || route.stops.some((x) => x.unload_after)) {
        route.stops.forEach((x) => delete x.unload_after);
        route.unloadStale = true;
      }
      route.unloads = 0;
    };
    const focusStop = (id) => out.querySelector(`[data-request-id="${id}"] .ctl button:not(:disabled)`)?.focus({ preventScroll: true });
    const move = (ri, i, d) => { const a = p.routes[ri].stops, j = i + d; if (j < 0 || j >= a.length || !remember()) return; const id = a[i].request_id; [a[i], a[j]] = [a[j], a[i]]; clearUnload(ri); clearTimes(); draw(); focusStop(id); };
    const toCrew = (ri, i, target) => { if (target === '' || !remember()) return; clearUnload(ri); if (target !== 'OUT') clearUnload(+target); const [x] = p.routes[ri].stops.splice(i, 1); if (target === 'OUT') p.unassigned.push({ request_id: x.request_id, reason: '담당자가 제외', must_today: !!R[x.request_id].must_today }); else p.routes[+target].stops.push({ request_id: x.request_id, eta: '' }); clearTimes(); draw(); focusStop(x.request_id); };
    const intermediateUnloads = (rt) => (rt.unloads || 0) - Number(rt.stops.at(-1)?.unload_after?.final === true);
    const cols = p.routes.map((rt, ri) => h('div', { class: `card route route-card c${(ri % 4) + 1}`, 'data-route-crew': rt.crew_id }, h('h2', {}, h('span', { class: 'swatch', 'aria-hidden': 'true' }), `${rt.crew_name} · ${rt.stops.length}곳`, rt.end ? h('span', { class: 'muted' }, ` 예상 ${finalReturn && rt.stops.length ? '차고지 복귀' : '종료'} ${rt.end}`) : null, intermediateUnloads(rt) ? chip(`반입지 경유 ${intermediateUnloads(rt)}회`) : null,
        rt.lunch ? chip(`쉬는 시간 ${rt.lunch.start}부터 ${rt.lunch.minutes}분`) : null),
      h('p', { class: 'muted small', 'aria-label': `${rt.crew_name} 차고지` }, `출발: ${rt.depot?.label || boot.settings.depot.label || '차고지'} · 종료: ${p.res.end_site?.label || rt.depot?.label || boot.settings.depot.label || '차고지'}`),
      !p.needsReview && rt.drive_min != null ? h('p', { class: 'route-metrics' },
        `이동 약 ${rt.drive_min}분 · 현장 작업 ${rt.work_min}분 · 총 ${rt.duration_min}분 · ${rt.road_summary?.source === 'OSRM'
          ? `도로 ${rt.road_summary.distance_km}km · 유료도로 제외`
          : `직선 합계 ${rt.road_summary?.distance_km ?? rt.distance_km}km`} (출발·반입지·복귀 포함)`) : null,
      rt.unloadStale ? h('div', { class: 'notice warn small' }, finalReturn
        ? '순서 유지 재계산으로 적재량과 반입지 도착·차고지 복귀 시각을 확인하세요.'
        : '순서를 바꿔 반입지 경유 위치가 지워졌습니다. 적재가 넘치지 않는지 확인하거나 [노선 계산]을 다시 하세요.') : null,
      rt.overAt != null ? h('div', { class: 'notice warn small over-note' }, `${rt.overAt + 1}번부터 누적 적재(추정)가 차량 용량(${rt.capacity_m3 || 8}m³${rt.capacity_kg ? ` · ${rt.capacity_kg.toLocaleString()}kg` : ''})을 넘습니다. 반입지에 들러야 하면 [노선 계산]을 다시 하거나 몇 곳을 다른 팀·다른 날로 옮기세요.`) : null,
      ...rt.stops.flatMap((x, i) => [h('div', { class: 'stopline', 'data-request-id': x.request_id }, h('span', { class: 's' }, i + 1),
        h('span', { class: 't' }, `${R[x.request_id].name} · ${R[x.request_id].address}${R[x.request_id].spot_note ? ' · ' + R[x.request_id].spot_note : ''}`, h('br'), h('span', { class: 'muted' }, `${x.eta ? '도착 ' + x.eta : '시간 재계산 필요'}${serviceText(x)}${loadTxt(x)}${R[x.request_id].appt[0] ? ` · 약속 ${R[x.request_id].appt[0]}~${R[x.request_id].appt[1] || ''}` : ''}`),
          h('small', { class: 'block muted' }, R[x.request_id].receipt_no),
          (R[x.request_id].items || []).length ? h('span', { class: 'stop-items small' }, h('br'), R[x.request_id].items.join(', ')) : null, h('br'),
          ...tagChips(x), x.over ? chip('적재 초과', 'bad') : null,
          R[x.request_id].must_today ? chip('오늘 필수', 'warn') : null,
          !p.needsReview && x.same_pickup > 1 ? chip(`같은 수거장 ${x.same_pickup}건`) : !p.needsReview && x.same_place > 1 ? chip(`인접 접수 ${x.same_place}건`) : null,
          R[x.request_id].dong ? chip(R[x.request_id].dong) : null,
          R[x.request_id].pref_crew_id && R[x.request_id].pref_crew_id !== rt.crew_id ? chip('동 담당 팀 아님', 'info') : null,
          kakaoLink(R[x.request_id], i + 1), map.visitButton(x.request_id, '지도에서 보기', 'small route-map-link')),
        h('span', { class: 'ctl' }, btn('▲', () => move(ri, i, -1), 'small', { 'aria-label': `${i + 1}번 위로`, disabled: p.busy || i === 0 }), btn('▼', () => move(ri, i, 1), 'small', { 'aria-label': `${i + 1}번 아래로`, disabled: p.busy || i === rt.stops.length - 1 }),
          h('select', { class: 'small', disabled: p.busy, 'aria-label': '다른 팀으로 이동', onchange: (e) => toCrew(ri, i, e.target.value) }, h('option', { value: '' }, '이동…'), ...p.routes.map((o, oi) => oi !== ri ? h('option', { value: oi, disabled: !!requiredCrew(R[x.request_id]) && requiredCrew(R[x.request_id]) !== o.crew_id }, o.crew_name) : null), h('option', { value: 'OUT' }, '이번 배정에서 빼기')))),
        x.unload_after ? h('div', { class: 'stopline unload' }, h('span', { class: 's' }, '⇩'), h('span', { class: 't' }, `${x.unload_after.label} ${x.unload_after.final ? '최종 하차' : finalReturn ? '중간 하차' : '하차'}`, h('br'),
          h('span', { class: 'muted' }, `${x.unload_after.eta ? '도착 ' + x.unload_after.eta : '시간 재계산 필요'} · 약 ${loadAmount(x.unload_after.volume_m3, x.unload_kg)} 비움 · ${x.unload_after.minutes}분`))) : null]),
      rt.stops.length && (rt.end_load_m3 || rt.end_load_kg) ? h('p', { class: 'muted small' }, `마지막에 실려 있는 양(추정) ${loadAmount(rt.end_load_m3, rt.end_load_kg)}`) : null));
    // 위치 없음: 두 좌표가 모두 없거나, 이전 자료에 한쪽만 남은 불완전 좌표(그 건만 미배정으로 남고 나머지는 계산됨)
    const lacksLoc = (q) => q.lat == null || q.lon == null;
    const noLoc = p.unassigned.filter((u) => R[u.request_id] && lacksLoc(R[u.request_id])).length;
    const un = h('div', { class: 'card' }, h('h2', {}, `미배정 ${p.unassigned.length}건`),
      noLoc ? h('div', { class: 'row' }, btn(`위치 없는 ${noLoc}건 주소 자료로 찾기`, wrap(async () => { const g = await post('geocode/missing', { date: s.date }); if (!current() || s.plan !== p) return; toast(`찾음 ${g.found}건 · 못 찾음 ${g.missing}건.`); if (p.adjusted) { p.revision++; p.needsReview = true; clearTimes(); draw(); } else await calc(); }, msg), 'small'),
        h('span', { class: 'muted' }, '찾은 위치는 건물 출입구 기준입니다.')) : null, ...p.unassigned.map((u, i) => h('div', { class: 'stopline' },
        h('span', { class: 't' }, R[u.request_id] ? `${R[u.request_id].receipt_no} · ${R[u.request_id].name} · ${R[u.request_id].address}` : u.request_id, h('br'), h('span', { class: 'muted' }, u.reason), map.visitButton(u.request_id, '지도에서 보기', 'small route-map-link')),
      R[u.request_id] && (lacksLoc(R[u.request_id]) || /위치 확인 필요/.test(u.reason || '')) ? btn('위치 지정', () => go(`#/request/${u.request_id}`), 'small') : null,
      R[u.request_id] ? btn('다른 날로 미루기', wrap(async () => {
        const r = await postponeDlg([u.request_id], R[u.request_id].dong, s.date, `${R[u.request_id].name} · ${R[u.request_id].address}`);
        if (!r) return;
        if (!current() || s.plan !== p) return;
        p.unassigned = p.unassigned.filter((row) => row.request_id !== u.request_id); p.revision++; p.needsReview = true; p.history = []; clearTimes(); draw();
      }, msg), 'small') : null,
      h('select', { class: 'small', disabled: p.busy || !R[u.request_id] || lacksLoc(R[u.request_id]) || /위치 확인 필요/.test(u.reason || ''), 'aria-label': '팀에 넣기', onchange: (e) => { if (e.target.value === '' || !remember()) return; const [x] = p.unassigned.splice(i, 1); clearUnload(+e.target.value); p.routes[+e.target.value].stops.push({ request_id: x.request_id, eta: '' }); clearTimes(); draw(); focusStop(x.request_id); } },
        h('option', { value: '' }, '팀에 넣기…'), ...p.routes.map((o, oi) => h('option', { value: oi, disabled: !!R[u.request_id] && !!requiredCrew(R[u.request_id]) && requiredCrew(R[u.request_id]) !== o.crew_id }, o.crew_name))))));
    const adjReason = h('input', { 'aria-label': '노선 조정 사유', placeholder: '조정 사유 (예: 골목 진입 불가로 순서 변경)', value: p.adjustReason || '', style: 'flex:1;min-width:180px', oninput: (e) => { p.adjustReason = e.target.value; } });
    const crewStale = crewKey(p.crewIds) !== crewKey(selectedCrews());
    const planStale = p.date !== date.value || crewStale;
    const roadBlockers = p.needsReview ? [] : p.res.route_blockers || [];
    const confirmBtn = btn('배정 확정', wrap(async () => {
      if (!current() || s.plan !== p) return;
      if (roadBlockers.length || p.needsReview || p.busy) throw new Error('순서를 확인하고 노선을 다시 계산하세요.');
      const confirmSeq = requestSeq, revision = p.revision;
      const snapshot = { routes: copy(p.routes), reason: adjReason.value, adjusted: !!p.adjusted, basis: p.res.depot_basis };
      const planCurrent = () => current() && confirmSeq === requestSeq && s.plan === p && p.revision === revision && !p.needsReview && p.date === date.value && crewKey(p.crewIds) === crewKey(selectedCrews());
      if (p.date !== date.value) throw new Error(`이 결과는 ${md(p.date)} 계산 결과입니다. 날짜를 바꿨으면 [노선 계산]을 다시 하세요.`);
      if (crewKey(p.crewIds) !== crewKey(selectedCrews())) throw new Error('수거팀 선택이 바뀌었습니다. [노선 계산]을 다시 하세요.');
      if (p.adjusted && !adjReason.value.trim()) { adjReason.focus(); throw new Error('추천에서 순서·팀을 바꿨습니다. 조정 사유를 적어 주세요.'); }
      // 이미 휴대폰에 보낸(받은) 배정을 다시 확정하면 새 갱신본 → 수거팀이 QR을 다시 받아야 한다
      const bs = await api('batches?date=' + p.date);
      if (!planCurrent()) return;
      const got = bs.filter((b) => b.status === 'ACTIVE' && b.bundles[0] && b.bundles[0].receipt_confirmed_at), shown = bs.filter((b) => b.status === 'ACTIVE' && b.bundles[0] && !b.bundles[0].receipt_confirmed_at);
      if ((got.length || shown.length) && !(await confirmDlg('수거팀이 QR을 다시 받아야 합니다',
        `${[...got, ...shown].map((b) => b.crew_name).join(', ')}에 ${md(p.date)} 목록을 이미 ${got.length ? '보냈고 휴대폰이 받았습니다' : 'QR로 표시했습니다'}. 다시 확정하면 새 갱신본이 생겨 [목록 전송]에서 QR을 다시 보여 줘야 하고, 수거팀은 새 목록을 받아야 합니다. 한두 건만 바꾸려면 [현재 배정 불러오기]가 낫습니다.`, { ok: '다시 확정' }))) return;
      if (!planCurrent()) return;
      const overs = snapshot.routes.filter((rt) => rt.overAt != null);
      if (overs.length && !(await confirmDlg('적재 초과', `${overs.map((rt) => `${rt.crew_name} ${rt.overAt + 1}번부터`).join(', ')} 누적 적재(추정)가 차량 용량을 넘습니다. 그대로 확정할까요? (추정치이므로 현장에서 반입지를 더 들를 수 있습니다)`, { ok: '그대로 확정' }))) return;
      if (!planCurrent()) return;
      const plan = {}; snapshot.routes.forEach((rt) => { plan[rt.crew_id] = rt.stops.map((x) => ({ request_id: x.request_id, eta: x.eta || '', unload_after: x.unload_after || null })); });
      let res;
      try {
        res = await post('assign', { date: p.date, plan, adjusted: snapshot.adjusted, adjust_reason: snapshot.reason, depot_basis: snapshot.basis });
      } catch (error) {
        if (!roadRulesChanged(error)) throw error;
        if (current() && s.plan === p) { flagRoadReview(p); draw(); }
        return;
      }
      if (!planCurrent()) { if (current() && s.plan === p) toast('확정을 누른 배정은 저장됐습니다. 이후 조정한 안은 다시 검토하고 확정하세요.', true); return; }
      toast(`배정 확정: ${res.map((b) => `${b.count}곳(갱신본 ${b.assign_ver})`).join(', ')}`); s.plan = null; go(`#/send?date=${p.date}`);
    }, planMsg), 'primary', { disabled: planStale || roadBlockers.length > 0 || p.needsReview || p.busy || !p.routes.some((route) => route.stops.length) });
    const nStops = p.routes.reduce((a, rt) => a + rt.stops.length, 0);
    const lastEnd = p.routes.map((rt) => rt.end).filter(Boolean).sort().pop();
    const summary = p.routes.map((rt) => `${rt.crew_name} ${rt.stops.length}곳`).join(' · ') + (p.unassigned.length ? ` · 미배정 ${p.unassigned.length}건` : '');
    const note = p.res.matrix_source === 'KAKAO' ? p.res.matrix_note : `이동시간: ${(p.res.matrix_note || '').replace('로컬 OSRM', 'PC 안의 도로 자료') || '계산할 지점 없음'}`;
    const hasOsrmFallback = p.res.matrix_info?.requested === 'OSRM' && p.res.matrix_info.fallback_pairs > 0;
    const filter = h('input', { type: 'search', 'aria-label': '노선 접수 찾기', placeholder: '접수번호 · 이름 · 주소로 찾기', value: p.q || '', oninput: (e) => { p.q = e.target.value; applyFilter(); } });
    const applyFilter = () => out.querySelectorAll('.stopline[data-request-id]').forEach((row) => { const request = R[row.dataset.requestId]; row.hidden = !!p.q && ![request.receipt_no, request.name, request.address, request.dong].join(' ').toLowerCase().includes(p.q.trim().toLowerCase()); });
    const undo = btn('조정 되돌리기', () => { const previous = p.history?.pop(); if (!previous || p.busy) return; Object.assign(p, previous); p.revision++; draw(); }, 'small', { disabled: p.busy || !p.history?.length });
    out.replaceChildren(...[planStale ? h('div', { class: 'notice bad plan-stale', role: 'alert' }, h('strong', {}, `${md(p.date)} 계산 결과입니다. `), crewStale ? '수거팀 선택을 바꿨으므로 이 결과로는 확정할 수 없습니다. [노선 계산]을 다시 하세요.' : `수거일을 ${md(date.value)}로 바꿨으므로 이 결과로는 확정할 수 없습니다. [노선 계산]을 다시 하거나 날짜를 되돌리세요.`) : null,
      h('div', { class: 'dispatch-tools' }, filter, undo, btn(p.busy ? '시간·적재 확인 중…' : '순서 유지 재계산', reviewPlan, 'primary small', { disabled: planStale || p.busy || !nStops })),
      p.needsReview ? h('div', { class: 'notice warn', role: 'status' }, p.roadRulesChanged
        ? '도로 통행 정보가 바뀌었습니다. 방문 순서를 보관했습니다. 순서 유지 재계산 후 확정하세요.'
        : '순서·팀이 바뀌어 시간 재계산이 필요합니다. 조정안은 보관됩니다. 순서 유지 재계산 후 확정하세요.') : null,
      ...roadBlockers.map((issue) => h('p', { class: 'notice bad', role: 'alert' }, `${issue.crew_name} · ${issue.message} 배정 확정이 보류되었습니다.`)),
      h('div', { class: 'notice matrix-note' }, note,
        p.res.unload_site && (!finalReturn || p.res.summary?.auto_unloads || p.res.summary?.trips_per_crew > 1) ? ` · 적재가 차면 ${p.res.unload_site.label || '반입지'}에 들러 비움` : null,
        !p.res.unload_site ? ' · 반입지 좌표가 없어 차량 1회 적재 안에서만 계산 (설정에서 지정)' : null,
        finalReturn ? ' · 최종 하차 후 차고지 복귀' : p.res.end_site ? ` · 마지막에 ${p.res.end_site.label || '종료지'}로` : null,
        p.res.infeasible ? h('strong', {}, ' · 해를 찾지 못했습니다. 차량·근무시간·필수 포함 조건을 조정하세요.') : null,
        hasOsrmFallback ? h('div', { class: 'row' }, btn('도로 기준 다시 계산', (event) => (p.adjusted ? reviewPlan : calc)(event, true), 'small', { disabled: planStale || p.busy || (p.adjusted && !nStops) })) : null),
      daySummaryCard(p.res),
      h('div', { class: 'kpis compact' }, ...[['배정 팀', `${p.routes.length}팀`, ''], ['방문 지점', `${nStops}곳`, ''], ['미배정', `${p.unassigned.length}건`, p.unassigned.length ? 'warn' : 'ok'],
        ['반입지 경유', `${p.routes.reduce((a, rt) => a + intermediateUnloads(rt), 0)}회`, ''], ['마지막 예상 종료', lastEnd || '—', '']].map(([k, v, c]) => h('div', { class: 'kpi ' + c }, h('span', { class: 'k' }, k), h('b', { class: 'v' }, v)))),
      h('div', { class: 'dispatch-grid' }, h('div', { class: 'mapcol' }, h('div', { class: 'card mapcard' }, h('div', { class: 'panel-h' }, h('h2', {}, '계산안 지도 (미확정)')), map.element,
        h('p', { class: 'muted small' }, '핀 번호는 팀-방문 순서입니다. 실선은 도로, 점선은 직선입니다.'))),
        h('div', { class: 'routecol' }, h('div', { class: 'routecol-h' }, h('b', {}, '팀별 방문 순서'), h('span', { class: 'muted small' }, '▲▼로 순서 변경, [이동…]으로 팀 변경')), h('div', { class: 'cols' }, ...cols), un)),
      h('section', { class: 'dispatch-final', role: 'region', 'aria-label': '확정 전 확인' }, h('h2', {}, '확정 전 확인'),
        h('p', {}, `${p.date} · ${summary}`), h('p', { class: 'muted small' }, '선택한 팀의 기존 배정을 새 갱신본으로 바꿉니다. 미배정 접수는 이번 목록에 포함되지 않습니다.'),
        p.unassigned.some((u) => u.must_today) ? h('p', { class: 'notice warn' }, '오늘 필수 접수가 미배정으로 남아 있습니다. 담당팀 선택과 방문 약속 시간, 미배정 사유를 확인하세요.') : null),
      h('div', { class: 'actionbar' }, h('b', {}, summary), p.adjusted ? adjReason : h('span', { class: 'muted' }, '추천 순서 그대로 확정합니다.'), h('span', { class: 'grow' }), planMsg, confirmBtn)].filter(Boolean));
    applyFilter();
  };
  draw();
  const setDay = (day) => { date.value = day; date.dispatchEvent(new Event('change')); };
  const pickCrews = (all) => { revealCrewOptions(); s.crews = new Set(all ? crews.map((c) => c.id) : []); crewBox.querySelectorAll('input').forEach((input) => { input.checked = all; }); requestSeq++; s.edit = null; syncCalc(); draw(); };
  view = h('div', { class: 'dispatch' }, h('h1', {}, '배정·노선'), progress,
    h('div', { class: 'card searchbox', role: 'group', 'aria-label': '조회조건' },
      h('div', { class: 'cond dispatch-date' }, h('label', { class: 'cond-l', for: 'dp-date' }, '수거일'),
        h('div', { class: 'cond-v' }, date, btn('이전날', () => setDay(moveDay(date.value, -1)), 'small'), btn('오늘', () => setDay(kstDay()), 'small'), btn('다음날', () => setDay(moveDay(date.value, 1)), 'small'))),
      h('section', { class: 'dispatch-confirmed-summary', 'aria-label': '확정 배차 요약' },
        h('div', { class: 'panel-h' }, h('h2', {}, '확정 배차'), confirmedToggle), confirmedSummary, confirmedPanel),
      crewOptions,
      h('div', { class: 'dispatch-tools' }, btn('전체 팀', () => pickCrews(true), 'small'), btn('선택 해제', () => pickCrews(false), 'small'), h('label', {}, '자동 계산 ', quality)),
      h('div', { class: 'cond-btns' }, calcBtn,
        ['ADMIN', 'INTAKE'].includes(boot.me.role) ? btn('현재 배정 불러오기', loadCurrent, '', { title: '확정 배정의 변경을 검토합니다.' }) : null),
      crews.length ? null : h('p', { class: 'err' }, '설정에서 수거팀을 먼저 만드세요.'), msg),
    out);
  setTimeout(() => { if (current() && !mapRequest) loadConfirmedMap(); }, 0);
  return view;
}

// 다른 날로 미루기: 날짜 직접 또는 가장 빠른 가능일(동 수거 요일·한도·휴무일 반영) + 사유 코드
async function postponeDlg(ids, dong, fromDate, label, previousDay = false) {
  const next = moveDay(fromDate, 1);
  const start = next > boot.today ? next : boot.today;
  const d = h('input', { type: 'date', ...(previousDay ? { value: start, min: start } : {}) });
  const hint = h('span', { class: 'muted small' });
  const pick = wrap(async () => {
    const c = await api(`calendar?${new URLSearchParams({ start, days: 1, dong: dong || '' })}`);
    if (!c.earliest) throw new Error('120일 안에 여유 있는 날이 없습니다.');
    d.value = c.earliest; hint.textContent = `${dong || '전체'} 기준 가장 빠른 가능일`;
  });
  if (!previousDay) pick();
  const r = await reasonDlg(previousDay ? '미수거 접수 일정 옮기기' : '다른 날로 미루기', boot.postpone_codes, {
    ok: previousDay ? '일정 옮기기' : '미루기', code: previousDay ? 'REVISIT' : 'OVER_CAPACITY', label: '미루는 사유',
    lead: [h('p', {}, label)], before: [h('label', { class: 'f' }, '새 수거 예정일', d), h('div', { class: 'row' }, btn('가장 빠른 가능일', pick, 'small'), hint)],
    submit: (v) => {
      if (!d.value) throw new Error('날짜를 고르세요.');
      if (previousDay && d.value < start) throw new Error('오늘 이후의 수거일을 고르세요.');
      return post('requests/bulk', { action: 'reschedule', ids, date: d.value, ...v,
        ...(previousDay ? { from_date: fromDate } : {}) });
    } });
  if (r) {
    (r.warnings || []).forEach((w) => toast(w, true));
    toast(previousDay ? d.value + ' 수거 일정으로 옮겼습니다.' : `${d.value}로 미뤘습니다`);
  }
  return r;
}

// ------------------------------------------------------------ 전송

export {
  LOAD_TAG_CLS, daySummaryCard, kakaoLink, postponeDlg, screenDispatch,
};
