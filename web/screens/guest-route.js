import { btn, h, toast } from '../core.js';
import { attachDongBoundaries, boundaryCredit } from '../dong-boundaries.js';
import { createMap, localMapStyle, pin } from '../map.js';

const sites = { mid: '중간 하차', final: '최종 하차', depot: '차고지 복귀', end: '종료지' };
export const pinLabels = { mid: '하차', final: '하차', depot: '복귀', end: '종료' };
export const destinationTitle = node => node.kind === 'stop' ? node.seq + '번 수거지' : [sites[node.kind], node.label].filter(Boolean).join(' · ');

function copyAddress(address) {
  const fallback = h('input', { readonly: true, value: address, hidden: true, 'aria-label': '길게 눌러 복사할 주소' });
  const button = btn('주소 복사', async () => {
    try { await navigator.clipboard.writeText(address); if (button.isConnected) toast('주소를 복사했습니다'); }
    catch {
      if (!button.isConnected) return;
      fallback.hidden = false; fallback.focus(); fallback.select(); toast('선택한 주소를 길게 눌러 복사하세요');
    }
  }, 'ghost');
  return h('div', {}, button, fallback);
}

export function destinationActions(node, address, openMap, id) {
  if (node.point) return btn('지도 보기', () => openMap(node, address, id), 'ghost', { id, 'aria-label': destinationTitle(node) + ' 지도 보기' });
  return h('div', {}, h('p', { class: 'small' }, node.kind === 'stop'
    ? (address ? '이 수거지의 지도 좌표가 없습니다.' : '배차표에서 수거 위치를 확인하세요.')
    : '좌표 없음 · 배차표에서 위치 확인'), address ? copyAddress(address) : null);
}

// 화면을 닫거나 잠글 때, 불러오는 도중이더라도 지도와 타이머를 정리한다.
export function showGuestMap(body, node, address, { online, close }) {
  const title = destinationTitle(node), [lat, lon] = node.point;
  const panel = h('section', { 'aria-label': '목적지 지도' });
  const back = btn('배차로 돌아가기', close, 'ghost');
  const area = h('div', { class: 'mapbox', role: 'region', 'aria-label': title + ' 위치' });
  const boundaries = h('input', { type: 'checkbox', checked: true });
  const note = h('p', { class: 'small', role: 'status' });
  const localNotice = '기기에 저장된 행정동 경계와 목적지 위치를 표시합니다.';
  note.textContent = online ? '바탕 지도를 불러오는 중입니다.' : localNotice;
  panel.append(back, h('h2', {}, title), h('p', {}, address || node.label || ''),
    h('p', { class: 'small' }, '위도 ' + lat + ' · 경도 ' + lon), area,
    h('label', {}, boundaries, ' 행정동 구역 표시'), note, boundaryCredit());
  if (address) panel.append(copyAddress(address));
  body.replaceChildren(panel); back.focus();
  let map, timer, closed = false;
  async function load() {
    try {
      const result = await createMap(area, { center: [lon, lat], zoom: online ? 16 : 14, online });
      map = result.map;
      if (closed || !panel.isConnected) { map.remove(); return; }
      if (online) {
        const ready = () => { clearTimeout(timer); note.textContent = '배차 QR에 저장된 목적지입니다.'; map.off('error', offline); };
        const offline = () => {
          clearTimeout(timer); map.off('style.load', ready); map.off('error', offline);
          note.textContent = localNotice;
          map.setStyle(localMapStyle());
        };
        if (map.isStyleLoaded()) ready();
        else { timer = setTimeout(offline, 4000); map.once('style.load', ready); map.once('error', offline); }
      }
      attachDongBoundaries(map, boundaries);
      pin(result.ml, map, { lng: lon, lat, label: node.kind === 'stop' ? String(node.seq) : pinLabels[node.kind], name: title });
    } catch {
      if (!closed && panel.isConnected) { area.hidden = true; note.textContent = '이 휴대폰에서 지도를 열 수 없습니다. 위의 좌표와 배차표를 확인하세요.'; }
    }
  }
  load();
  return () => { closed = true; clearTimeout(timer); map?.remove(); };
}
