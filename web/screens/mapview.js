// 휴대폰 화면: 지도·위치 지정
import * as M from '../map.js';
import * as S from '../store.js';
import { boundaryCredit } from '../dong-boundaries.js';
import { deriveStop, isStopDone } from '../fees.js';
import { hasCoord } from '../nav.js';
import { addEvent, backBtn, btn, commit, findStop, go, h, isSolo, liveMap, msgBox, pcStops, pcWorkDate, savedToast, say, setLiveMap, setMapEnabled, st, toast, todayKST, ui } from '../core.js';
import { addrSearch } from './intake.js';
import { stopState } from './stoplist.js';
import { screenGuestList } from './guest-list.js';
import { destinationTitle, pinLabels } from './guest-route.js';
import { visitMap } from './visit-map.js';

// 핀 하나의 표시: 번호, 이름 "{n}번 · {진행 상태}"(목록 카드와 같은 판정 stopState), 진행 모양(완료 ✓·미수거/보류 점선은 style.css), 고른 핀
function pinFor(s, d, focusId = null) {
  const state = stopState(s, d);
  return { label: String(s.seq), name: `${s.seq}번 · ${state.label}`, cls: 'p-' + state.progress + (s.request_id === focusId ? ' focus' : '') };
}
const mapNotice = () => h('p', { class: 'small' }, '바탕 지도 조각만 OpenFreeMap에서 받습니다. 이름·연락처·주소와 핀 위치는 지도 서버로 보내지 않습니다.');
function mapStops() {
  if (isSolo()) {
    const view = ui.soloView || 'TODAY', today = todayKST(), tomorrow = todayKST(1);
    return st.requests.filter(s => {
      if (s.removed || s.pii_purged) return false;
      if (view === 'CANCELLED') return s.status === 'CANCELLED';
      if (s.status === 'CANCELLED') return false;
      if (view === 'OPEN') return !isStopDone(s, deriveStop(s, st.events));
      return s.planned_date === (view === 'TOMORROW' ? tomorrow : today);
    }).sort((a, b) => (a.planned_date || '').localeCompare(b.planned_date || '') || a.seq - b.seq);
  }
  return pcStops().filter(s => !s.removed && !s.pii_purged && s.status !== 'CANCELLED' && !(s.field && s.planned_date !== pcWorkDate()));
}

const pointOf = loc => hasCoord(loc) ? [Number(loc.lon), Number(loc.lat)] : null;

function siteVisit(node, point) {
  const title = destinationTitle(node);
  const label = node.kind === 'final' ? '최종 하차' : pinLabels[node.kind];
  return {kind:node.kind, title, address:node.label, point, marker:{label, name:title, cls:'visit-site-' + node.kind}};
}

function deviceVisits(focusId) {
  const visits = [];
  let stops = mapStops();
  const focus = focusId && findStop(focusId);
  const separate = focus && !stops.includes(focus);
  if (separate) stops = focus.pii_purged || focus.removed ? [] : [focus];
  let finalSite = !separate && !isSolo() && st.daylist?.final_unload;
  for (const s of stops) {
    const d = deriveStop(s, st.events);
    visits.push({kind:'stop', s, title:destinationTitle({kind:'stop', seq:s.seq}), address:s.address || s.dong || '',
      point:pointOf(d.loc), day:isSolo() ? s.planned_date : null, marker:pinFor(s, d, focusId),
      open:() => go('#/stop/' + s.request_id)});
    const site = !separate && !isSolo() && s.unload_after;
    if (site?.final) finalSite ||= site;
    else if (site) visits.push(siteVisit({kind:'mid', label:site.label}, pointOf(site)));
  }
  if (finalSite) {
    visits.push(siteVisit({kind:'final', label:finalSite.label}, pointOf(finalSite)));
    if (finalSite.depot) visits.push(siteVisit({kind:'depot', label:finalSite.depot.label}, pointOf(finalSite.depot)));
  }
  return visits;
}

function qrVisits(plan, openVisit) {
  return plan.nodes.map((node, index) => {
    const point = node.point && pointOf({lat:node.point[0], lon:node.point[1]});
    if (node.kind !== 'stop') return siteVisit(node, point);
    const s = plan.bySeq.get(node.seq);
    const title = destinationTitle(node), isNext = index === plan.nextIndex, recorded = plan.recorded.has(node.seq);
    return {kind:'stop', s, title, point, address:s.address || s.dong || '',
      marker:{label:String(s.seq), name:title + (isNext ? ' · 다음 수거지' : recorded ? ' · 기록 있음' : ''),
        cls:isNext ? 'focus' : recorded ? 'p-STARTED' : ''}, open:() => openVisit(node.seq)};
  });
}

async function screenMap(arg) {
  const dispatch = arg === 'dispatch', focusId = dispatch ? null : arg;
  let useGuest = dispatch;
  if (!dispatch && !focusId && !isSolo() && st.mapEnabled) {
    const owner = st, route = location.hash;
    const [pc, device] = await Promise.all([S.getRaw('pc'), S.getRaw('device')]);
    if (owner !== st || location.hash !== route || !S.isUnlocked()) return h('main');
    useGuest = !pc || !device;
  }
  if (useGuest) {
    const guest = await screenGuestList({mapView: (view, list, plan, openVisit) => {
      drawMap(view, null, {list, plan, openVisit}, dispatch);
    }});
    if (guest) return guest;
    if (dispatch) return h('main', {}, backBtn('#/guest-list'), h('p', {class:'empty'}, '받은 배차 목록이 없습니다.'));
  }
  return drawMap(h('main'), focusId);
}

function drawMap(view, focusId, guest = null, dispatch = false) {
  const back = dispatch ? backBtn('#/guest-list') : focusId ? backBtn('#/stop/' + focusId) : backBtn();
  view.append(h('header', {class:'bar'}, back, h('h1', {class:'bar-title'}, '배차 지도')));
  if (!st.mapEnabled && !dispatch) {
    view.append(h('p', {class:'empty'}, '지도가 꺼져 있습니다.'),
      h('div', {class:'empty-actions'}, btn('지도 켜기', () => setMapEnabled(true), 'big')));
    return view;
  }
  const visits = guest ? qrVisits(guest.plan, guest.openVisit) : deviceVisits(focusId);
  const pickups = visits.filter(v => v.s);
  const selected = guest ? guest.plan.nextIndex : focusId ? visits.findIndex(v => v.s?.request_id === focusId) : -1;
  if (guest) {
    const detail = [guest.list.work_date, '방문 ' + pickups.length + '곳'];
    if (!guest.plan.work) detail.push('조회 전용');
    else if (guest.list.entry_until) detail.push('전일 수거 결과 입력');
    const next = visits[selected];
    view.append(h('section', {class:'card dispatch-map-team'}, h('h2', {}, guest.list.crew),
      h('p', {class:'small'}, detail.join(' · ')), next ? btn('다음 수거지 · ' + next.s.seq + '번 · ' +
        (next.address || '주소 보기'), next.open, 'ghost') : null));
  }
  view.append(visitMap(visits, {selected, focus:!!focusId, baseMapEnabled:!!st.mapEnabled}));
  const missing = pickups.filter(v => !v.point);
  if (missing.length) view.append(h('section', {class:'card'}, h('h2', {}, '위치 미지정 ' + missing.length + '건'),
    h('ul', {class:'stops'}, missing.map(({s, address, open}) => h('li', {}, guest
      ? btn(s.seq + '번 · ' + (address || '주소 미입력'), open, 'big')
      : h('a', {href:'#/pick/' + s.request_id, class:'stop'}, h('span', {class:'seq'}, s.seq),
          h('span', {class:'body'}, h('strong', {}, s.name), h('span', {class:'addr'}, address)),
          h('span', {class:'eta'}, '위치 지정 →')))))));
  view.append(boundaryCredit(), mapNotice());
  return view;
}

async function screenPick(id) {
  // id === 'unload': 반입지 위치(이 휴대폰에만 저장, 길안내용)
  const isUnload = id === 'unload';
  const stop = isUnload ? null : findStop(id);
  if (!isUnload && !stop) { go('#/home'); return h('main'); }
  const back = isUnload ? '#/unload' : `#/stop/${id}`;
  const d = isUnload ? { loc: st.unloadSite } : deriveStop(stop, st.events);
  let found = null; // 주소 검색으로 받은 좌표
  const box = h('div', { class: 'mapbox pick', id: 'map' }, h('div', { class: 'crosshair', 'aria-hidden': 'true' }));
  const msg = msgBox();
  // 지도 조각을 받지 못해도(인터넷·지도 서버 문제) 휴대폰 위치로 저장할 수 있게: 내 위치를 잡으면 그 좌표를 쓴다
  let gps = null, mapReady = false;
  const gpsNote = h('p', { class: 'small gps-note' });
  const save = btn('이 위치로 저장', async () => {
    let lat, lon, source = 'MANUAL';
    if (liveMap && mapReady) { const c = liveMap.getCenter(); lat = c.lat; lon = c.lng; }
    else if (found) { lat = found.lat; lon = found.lon; }
    else if (gps) { lat = gps.lat; lon = gps.lon; source = 'GPS'; }
    else return;
    lat = Math.round(lat * 1e6) / 1e6; lon = Math.round(lon * 1e6) / 1e6;
    if (found && Math.abs(lat - found.lat) < 2e-6 && Math.abs(lon - found.lon) < 2e-6) source = 'ADDR'; // 주소 검색 좌표 그대로
    if (isUnload) { st.unloadSite = { lat, lon }; await savedToast(commit(), '반입지 위치를 저장했습니다'); go(back); return; }
    if (isSolo()) { stop.lat = lat; stop.lon = lon; stop.geo_source = source; stop.updated_at = new Date().toISOString(); await commit(); }
    else await addEvent(stop, 'LOCATION_FIX', { lat, lon, source, ...(source === 'GPS' && gps.acc != null ? { acc: gps.acc } : {}) }); // PC 방식: 결과 파일로 PC에 전달
    toast('위치를 저장했습니다'); go(back);
  }, 'primary big', { disabled: true });
  const search = addrSearch({
    manual: '지도를 움직이거나 [지금 내 위치로 이동]으로 정해 주세요.', officeNote: false,
    forbid: () => (stop ? [stop.name, stop.phone] : []),
    onPick: (it, ll) => {
      if (!ll) { say(msg, '이 주소의 좌표를 받지 못했습니다. 지도를 움직여 맞춰 주세요.', true); return; }
      found = ll; gps = null; save.disabled = false;
      gpsNote.textContent = `주소 검색: ${it.road} (건물 출입구 좌표). 배출 위치가 다르면 지도를 움직여 맞춘 뒤 저장하세요.`;
      if (liveMap) liveMap.jumpTo({ center: [ll.lon, ll.lat], zoom: 18 });
    } });
  const myLoc = btn('📍 지금 내 위치로 이동', async () => {
    say(msg, '휴대폰 위치를 찾는 중…');
    const fix = await M.myFix({ ask: true, timeout: 15000 });
    if (!view.isConnected) return;
    if (!fix) { say(msg, '위치를 가져오지 못했습니다. 위치 권한과 GPS를 확인해 주세요.', true); return; }
    gps = fix; found = null; say(msg, '');
    gpsNote.textContent = `내 위치: 오차 약 ${fix.acc}m. 서 있는 곳이 배출 위치면 [이 위치로 저장]을 누르세요.`;
    if (liveMap) { liveMap.jumpTo({ center: [fix.lon, fix.lat], zoom: 18 }); mapReady = true; }
    save.disabled = false;
  }, 'big', { 'aria-label': '지금 내 위치로 이동' });
  const tilesFailed = () => {
    if (mapReady || box.querySelector('.map-empty')) return;
    myLoc.classList.add('primary');
    box.append(h('div', { class: 'map-empty' }, h('p', {}, '지도가 안 보입니다 (인터넷 또는 지도 서버 문제).'),
      h('p', { class: 'small' }, '배출 위치에 서서 아래 [지금 내 위치로 이동]을 누르면 지도 없이도 휴대폰 위치로 저장할 수 있습니다.')));
  };
  const view = h('main', { class: 'location-picker' },
    h('header', { class: 'bar' }, btn('← 취소', () => go(back), 'ghost'), h('h1', { class: 'bar-title' }, isUnload ? '반입지 위치 지정' : '배출 위치 지정')),
    h('div', { class: 'location-picker-content' },
      h('p', {}, isUnload ? '반입지(하차하는 곳)' : stop.pii_purged ? stop.receipt_no : `${stop.name} · ${stop.address}`),
      h('p', { class: 'small' }, '지도를 움직여 가운데 표시를 실제 위치에 맞추세요.'),
      box, gpsNote, msg, search, mapNotice()),
    h('footer', { class: 'footbar location-picker-actions' }, myLoc, save));
  setTimeout(async () => {
    if (!view.isConnected) return;
    // 화면 키보드가 열린 휴대폰에서는 레이아웃 높이와 실제로 보이는 높이가 다를 수 있다.
    const viewport = window.visualViewport;
    if (viewport) {
      const fit = () => {
        if (viewport.scale === 1) {
          view.style.setProperty('--picker-height', viewport.height + 'px');
          view.style.setProperty('--picker-top', viewport.offsetTop + 'px');
        } else {
          view.style.removeProperty('--picker-height');
          view.style.removeProperty('--picker-top');
        }
      };
      fit();
      viewport.addEventListener('resize', fit);
      viewport.addEventListener('scroll', fit);
      const observer = new MutationObserver(() => {
        if (view.isConnected) return;
        viewport.removeEventListener('resize', fit);
        viewport.removeEventListener('scroll', fit);
        observer.disconnect();
      });
      observer.observe(view.parentNode, { childList: true });
    }
    try {
      const { map } = await M.createMap(box, { center: d.loc ? [d.loc.lon, d.loc.lat] : M.DEFAULT_CENTER, zoom: d.loc ? 18 : 15 });
      if (!view.isConnected) { map.remove(); return; }
      setLiveMap(map);
      // 지도가 실제로 보일 때만(또는 원래 위치가 있거나 내 위치를 잡았을 때) 지도 가운데로 저장: 빈 화면에서 기본 좌표를 저장하지 않도록
      const ready = () => { mapReady = true; save.disabled = false; const e = box.querySelector('.map-empty'); if (e) e.remove(); myLoc.classList.remove('primary'); };
      const selected = found || gps;
      if (selected) map.jumpTo({ center: [selected.lon, selected.lat], zoom: 18 });
      if (selected || d.loc) ready();
      map.on('data', (e) => { if (e.dataType === 'source' && e.tile) ready(); });
      map.once('idle', () => { if (map.areTilesLoaded && map.areTilesLoaded() && map.loaded()) ready(); });
      map.on('error', () => setTimeout(tilesFailed, 1500));
      setTimeout(tilesFailed, 8000);
    } catch { say(msg, '지도를 불러오지 못했습니다.', true); tilesFailed(); }
  }, 0);
  return view;
}

// ------------------------------------------------------------ 결과 QR 표시 (역방향: 휴대폰 → PC 웹캠)

export {
  mapNotice, mapStops, pinFor, screenMap, screenPick,
};
