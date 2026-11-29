import { DONG_BOUNDARIES } from '/web/dong-boundaries-data.js';
import { boundaryCredit } from '/web/dong-boundaries.js';
import { h } from '../core.js';

function svg(tag, attrs) {
  const el = document.createElementNS('http://www.w3.org/2000/svg', tag);
  for (const [key, value] of Object.entries(attrs)) el.setAttribute(key, value);
  return el;
}

export function dongAreaMap(dongs, selected, choose) {
  const byName = new Map(dongs.map(d => [d.name, d]));
  const features = DONG_BOUNDARIES.features.filter(f => byName.has(f.properties.name));
  const current = dongs.find(d => d.id === selected);
  const section = h('section', { class: 'dw-area-map', 'aria-label': '행정동 구역 지도' },
    h('h2', {}, '행정동 구역 지도'));
  if (!features.length || (selected !== 'all' && !features.some(f => f.properties.name === current?.name))) {
    section.append(h('p', {}, selected === '-' ? '동 미지정 접수에는 표시할 구역이 없습니다.' : '이 조회 범위에 해당하는 행정동 경계 자료가 없습니다.'), boundaryCredit());
    return section;
  }
  const chart = svg('svg', { viewBox: '0 0 620 350', role: 'group', 'aria-label': '행정동 구역 선택' });
  const coords = features.flatMap(f => f.geometry.coordinates.flat(2));
  const xs = coords.map(p => p[0]), ys = coords.map(p => p[1]);
  const west = Math.min(...xs), north = Math.max(...ys);
  const dx = (Math.max(...xs) - west) * Math.cos(north * Math.PI / 180);
  const dy = north - Math.min(...ys), scale = Math.min(458 / dx, 322 / dy);
  const project = ([lon, lat]) => [
    134 + (458 - dx * scale) / 2 + (lon - west) * Math.cos(north * Math.PI / 180) * scale,
    14 + (322 - dy * scale) / 2 + (north - lat) * scale,
  ];
  // 밀집한 도심의 이름은 바깥에 배치하고, 각 동 안쪽 지점까지 연결한다.
  const sorted = features.map(f => ({ f, point: project(f.properties.label) })).sort((a, b) => a.point[1] - b.point[1]);
  const outlines = svg('g', {}), pointers = svg('g', { 'aria-hidden': 'true', 'pointer-events': 'none' }), labels = svg('g', {});
  chart.append(outlines, pointers, labels);
  sorted.forEach(({ f, point: [x, y] }, i) => {
    const dong = byName.get(f.properties.name), active = dong.id === selected;
    const d = f.geometry.coordinates.flatMap(poly => poly.map(ring =>
      'M' + ring.map(p => project(p).map(n => n.toFixed(2)).join(' ')).join('L') + 'Z')).join('');
    const path = svg('path', { d, class: active ? 'area active' : 'area', 'fill-rule': 'evenodd', 'data-dong': dong.id });
    path.addEventListener('click', () => choose(dong.id));
    outlines.append(path);
    const rowY = sorted.length === 1 ? 175 : 21 + i * 308 / (sorted.length - 1);
    const label = svg('g', { class: active ? 'area-label active' : 'area-label', role: 'button',
      tabindex: 0, 'aria-label': dong.name + ' 구역 선택', 'aria-pressed': String(active) });
    const text = svg('text', { x: 14, y: rowY + 5 });
    text.textContent = dong.name;
    pointers.append(svg('path', { d: 'M88 ' + rowY + ' L105 ' + rowY + ' L' + x + ' ' + y, class: active ? 'leader active' : 'leader' }),
      svg('circle', { cx: x, cy: y, r: 2.2, fill: '#204c50' }));
    label.append(svg('rect', { x: 4, y: rowY - 11, width: 82, height: 23, rx: 5 }), text);
    label.addEventListener('click', () => choose(dong.id));
    label.addEventListener('keydown', e => {
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); choose(dong.id); }
    });
    labels.append(label);
  });
  const status = current ? current.name + ' 선택됨' : features.length + '개 행정동';
  section.append(h('p', { class: 'muted small' }, status + ' · 구역이나 동 이름을 누르면 조회 범위가 바뀝니다.'), chart, boundaryCredit());
  return section;
}
