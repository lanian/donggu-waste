import { btn, h, msgBox, say, setLiveMap } from '../core.js';
import { attachDongBoundaries, dongBounds } from '../dong-boundaries.js';
import { canLoadBaseMap, createMap, DEFAULT_CENTER, localMapStyle, myPosition, pin } from '../map.js';

// QR과 PC 목록에는 방문점만 있다. 좌표가 없는 경유지나 다른 날짜를 건너뛰어 선을 잇지 않는다.
function orderSegments(visits) {
  const segments = [];
  for (let i = 1; i < visits.length; i++) {
    const a = visits[i - 1], b = visits[i];
    if ((a.day || '') !== (b.day || '') || !a.point || !b.point) continue;
    if (a.point[0] !== b.point[0] || a.point[1] !== b.point[1]) segments.push([a.point, b.point]);
  }
  return segments;
}

function installOrder(map, segments) {
  if (!segments.length || map.getSource('visit-order')) return;
  const geometry = {type:'MultiLineString', coordinates:segments};
  map.addSource('visit-order', {type:'geojson', data:{type:'Feature', properties:{}, geometry}});
  map.addLayer({id:'routes', type:'line', source:'visit-order',
    paint:{'line-color':'#174f94', 'line-width':3, 'line-dasharray':[2, 2], 'line-opacity':0.85}});
}

export function visitMap(visits, {selected, focus, baseMapEnabled}) {
  const placed = visits.filter(v => v.point);
  const segments = orderSegments(visits);
  const markers = new Map();
  let index = selected >= 0 ? selected : visits.length ? 0 : -1;
  let map, ml, me, cameraIntent = 0;
  let framing = focus && visits[index]?.point ? 'selected' : 'all';

  const area = h('div', {class:'mapbox', id:'map', role:'region', 'aria-label':'배차 지점 지도'});
  const mapNote = msgBox(), gpsNote = msgBox();
  const boundaries = h('input', {type:'checkbox', checked:true});
  const previous = btn('이전', () => selectVisit(index - 1), 'visit-step', {'aria-label':'이전 지점'});
  const next = btn('다음', () => selectVisit(index + 1), 'visit-step', {'aria-label':'다음 지점'});
  const recenter = btn('선택 지점', () => selectVisit(index), 'visit-step', {'aria-label':'선택 지점으로'});
  const select = h('select', {id:'visit-select', 'aria-label':'방문 지점 선택', onchange:() => selectVisit(Number(select.value))},
    visits.map((v, i) => h('option', {value:i}, (i + 1) + '. ' + v.title)));
  const position = h('span', {class:'visit-count'});
  const description = h('p', {class:'visit-description', 'aria-live':'polite', 'aria-atomic':'true'});
  const open = btn('수거지 열기', () => visits[index]?.open?.(), 'ghost visit-open');
  const nav = h('div', {class:'visit-navigation'}, h('div', {class:'visit-label'},
    h('label', {for:'visit-select'}, '방문 순서'), position, open), select, description,
    h('div', {class:'visit-steps'}, previous, recenter, next));

  const expand = btn('지도 크게 보기', toggleSize, 'visit-expand', {'aria-haspopup':'dialog'});
  const locate = btn('내 위치로', locateMe, 'visit-tool');
  const overview = btn('전체 보기', () => { cameraIntent++; framing = 'all'; fitAll(); }, 'visit-tool');
  const legend = h('p', {class:'visit-legend'}, '방문 순서 · 지점 사이를 점선으로 표시');
  const stage = h('div', {class:'visit-map-stage'}, area, segments.length ? legend : null);
  const tools = h('div', {class:'visit-map-tools'}, expand, overview, locate);
  const board = h('div', {class:'visit-map-board'}, tools, stage, visits.length ? nav :
    h('p', {class:'visit-empty'}, '표시할 방문 지점이 없습니다.'), h('div', {class:'visit-notices'}, gpsNote, mapNote));
  const normal = h('div', {class:'visit-map-normal'}, board);
  const dialog = h('dialog', {class:'visit-map-dialog', 'aria-label':'큰 배차 지도'});
  const view = h('section', {class:'visit-map'}, normal, dialog,
    h('label', {class:'map-boundary-toggle'}, boundaries, '행정동 구역 표시'));
  function resize() {
    if (!map || !view.isConnected) return;
    map.resize();
    if (framing === 'all') fitAll();
  }
  function toggleSize() {
    if (dialog.open) { dialog.close(); return; }
    dialog.append(board);
    expand.textContent = '큰 지도 닫기';
    dialog.showModal();
    expand.focus({preventScroll:true});
    resize();
  }
  dialog.addEventListener('close', () => {
    normal.append(board);
    expand.textContent = '지도 크게 보기';
    resize();
    if (view.isConnected) expand.focus({preventScroll:true});
  });

  function updateSelection() {
    const visit = visits[index];
    if (!visit) return;
    select.value = String(index);
    position.textContent = (index + 1) + ' / ' + visits.length;
    previous.disabled = index === 0;
    next.disabled = index === visits.length - 1;
    recenter.disabled = !map || !visit.point;
    open.hidden = !visit.open;
    description.textContent = [visit.address || (visit.kind === 'stop' ? '주소 미입력' : ''), visit.point ? '' : '좌표 없음 · 배차표에서 위치 확인'].filter(Boolean).join(' · ');
    for (const [i, marker] of markers) {
      const el = marker.getElement();
      if (i === index) el.setAttribute('aria-current', 'step');
      else el.removeAttribute('aria-current');
    }
  }
  function fitAll() {
    if (!map) return;
    if (!placed.length) { map.fitBounds(dongBounds, {padding:24, duration:0}); return; }
    if (placed.length === 1) { map.jumpTo({center:placed[0].point, zoom:16}); return; }
    const bounds = new ml.LngLatBounds();
    placed.forEach(visit => bounds.extend(visit.point));
    // 핀은 아래 꼭짓점이 좌표다. 양쪽 글자 폭과 오른쪽 위 확대·축소 단추 자리까지 확보한다.
    let halfPin = 22, pinHeight = 44;
    for (const marker of markers.values()) {
      const el = marker.getElement();
      halfPin = Math.max(halfPin, el.offsetWidth / 2);
      pinHeight = Math.max(pinHeight, el.offsetHeight);
    }
    const controls = area.querySelector('.maplibregl-ctrl-top-right');
    const w = area.clientWidth, h = area.clientHeight;
    const padding = {left:Math.min(w * 0.24, halfPin + 10), right:Math.min(w * 0.4, halfPin + (controls?.offsetWidth || 54) + 10),
      top:Math.min(h * 0.35, pinHeight + 10), bottom:Math.min(h * 0.2, 28)};
    map.fitBounds(bounds, {padding, maxZoom:16, duration:0});
  }
  function selectVisit(i) {
    if (i < 0 || i >= visits.length) return;
    index = i;
    cameraIntent++;
    framing = visits[i].point ? 'selected' : 'all';
    updateSelection();
    if (framing === 'selected') map?.jumpTo({center:visits[i].point, zoom:16});
    else fitAll();
  }
  async function locateMe() {
    const intent = ++cameraIntent;
    locate.disabled = true;
    say(gpsNote, '내 위치를 찾는 중…');
    try {
      const point = await myPosition();
      if (!board.isConnected || intent !== cameraIntent || !map) return;
      if (me) me.setLngLat(point);
      else me = pin(ml, map, {lng:point[0], lat:point[1], label:'나', name:'내 위치', cls:'me'});
      framing = 'me';
      map.jumpTo({center:point, zoom:16});
      say(gpsNote, '');
    } catch (e) {
      if (board.isConnected && intent === cameraIntent) say(gpsNote, e.message, true);
    } finally {
      locate.disabled = !map;
      if (intent !== cameraIntent) say(gpsNote, '');
    }
  }
  async function load() {
    if (!view.isConnected) return;
    try {
      const online = baseMapEnabled && await canLoadBaseMap();
      if (!view.isConnected) return;
      const center = visits[index]?.point || placed[0]?.point || DEFAULT_CENTER;
      const result = await createMap(area, {center, zoom:focus ? 17 : 14, online});
      if (!view.isConnected) { result.map.remove(); return; }
      ({map, ml} = result);
      setLiveMap(map);
      const size = new ResizeObserver(resize);
      size.observe(area);
      map.once('remove', () => size.disconnect());
      map.on('movestart', e => { if (e.originalEvent) { cameraIntent++; framing = 'manual'; } });
      const order = () => installOrder(map, segments);
      attachDongBoundaries(map, boundaries);
      map.on('style.load', order);
      if (map.isStyleLoaded()) order();
      else if (online) {
        const fallback = () => {
          stopWaiting();
          say(mapNote, '바탕 지도를 불러오지 못해 행정동 구역과 수거 위치를 표시합니다.');
          map.setStyle(localMapStyle());
        };
        const timer = setTimeout(fallback, 4000);
        function stopWaiting() {
          clearTimeout(timer);
          map.off('error', fallback);
          map.off('style.load', stopWaiting);
          map.off('remove', stopWaiting);
        }
        map.on('error', fallback);
        map.on('style.load', stopWaiting);
        map.on('remove', stopWaiting);
      }
      if (!online) say(mapNote, '기기 지도 · 행정동 경계와 방문 지점 표시');
      visits.forEach((visit, i) => {
        if (!visit.point) return;
        markers.set(i, pin(ml, map, {lng:visit.point[0], lat:visit.point[1], ...visit.marker,
          onClick:() => !dialog.open && visit.open ? visit.open() : selectVisit(i)}));
      });
      updateSelection();
      locate.disabled = overview.disabled = false;
      if (framing === 'all') fitAll();
      else if (visits[index]?.point) map.jumpTo({center:visits[index].point, zoom:focus ? 17 : 16});
    } catch {
      if (view.isConnected) say(mapNote, '지도를 열 수 없습니다. 방문 순서에서 지점과 주소를 확인하세요.', true);
    }
  }
  locate.disabled = overview.disabled = true;
  updateSelection();
  setTimeout(load, 0);
  return view;
}
