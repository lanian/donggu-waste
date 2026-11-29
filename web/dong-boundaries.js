import { DONG_BOUNDARIES } from './dong-boundaries-data.js';

const sourceUrl = 'https://github.com/vuski/admdongkor/tree/078ef4ac13b8bfeb215d2eabace49f4fdea71d5e/ver20261001';

export function boundaryCredit() {
  const credit = document.createElement('small');
  credit.className = 'boundary-credit';
  function link(label, href) {
    const a = document.createElement('a');
    a.textContent = label;
    a.href = href;
    a.target = '_blank';
    a.rel = 'noopener noreferrer';
    return a;
  }
  credit.append('행정동 경계 2026.10.01 · ', link('통계청 SGIS', 'https://sgis.kostat.go.kr'),
    ' (공공누리 제1유형) · ', link('가공 vuski/admdongkor', sourceUrl), ' · ',
    link('CC BY 4.0', 'https://creativecommons.org/licenses/by/4.0/'));
  return credit;
}

const ids = ['dong-area-fill', 'dong-area-line', 'dong-area-names'];
const vertices = DONG_BOUNDARIES.features.flatMap(f => f.geometry.coordinates.flat(2));
const lons = vertices.map(p => p[0]), lats = vertices.map(p => p[1]);
export const dongBounds = [[Math.min(...lons), Math.min(...lats)], [Math.max(...lons), Math.max(...lats)]];
const labelPoints = { type: 'FeatureCollection', features: DONG_BOUNDARIES.features.map(({ properties, id }) => ({
  type: 'Feature', properties: { icon: 'dong-label-' + id },
  geometry: { type: 'Point', coordinates: properties.label },
})) };

// 바탕 지도의 글꼴 서버 없이도 한글 동 이름을 표시한다.
function labelImage(name) {
  const canvas = document.createElement('canvas');
  canvas.width = 144;
  canvas.height = 40;
  const ctx = canvas.getContext('2d');
  ctx.font = '600 24px "Malgun Gothic", "Apple SD Gothic Neo", sans-serif';
  ctx.textAlign = 'center';
  ctx.textBaseline = 'middle';
  ctx.lineJoin = 'round';
  ctx.lineWidth = 5;
  ctx.strokeStyle = '#ffffff';
  ctx.fillStyle = '#165c60';
  ctx.strokeText(name, 72, 20);
  ctx.fillText(name, 72, 20);
  return ctx.getImageData(0, 0, canvas.width, canvas.height);
}

export function attachDongBoundaries(map, checkbox, styleReady = false) {
  function toggle() {
    for (const id of ids) {
      if (map.getLayer(id)) map.setLayoutProperty(id, 'visibility', checkbox.checked ? 'visible' : 'none');
    }
  }
  function install() {
    if (map.getLayer(ids[0])) return;
    const before = map.getLayer('routes') ? 'routes' : undefined;
    map.addSource('dong-areas', { type: 'geojson', data: DONG_BOUNDARIES });
    map.addSource('dong-labels', { type: 'geojson', data: labelPoints });
    for (const { id, properties } of DONG_BOUNDARIES.features) {
      const imageId = 'dong-label-' + id;
      if (!map.hasImage(imageId)) map.addImage(imageId, labelImage(properties.name), { pixelRatio: 2 });
    }
    const visibility = checkbox.checked ? 'visible' : 'none';
    map.addLayer({ id: ids[0], type: 'fill', source: 'dong-areas', layout: { visibility },
      paint: { 'fill-color': '#12848a', 'fill-opacity': 0.07 } }, before);
    map.addLayer({ id: ids[1], type: 'line', source: 'dong-areas', layout: { visibility },
      paint: { 'line-color': '#227579', 'line-width': 1.6, 'line-opacity': 0.85, 'line-dasharray': [4, 2] } }, before);
    map.addLayer({ id: ids[2], type: 'symbol', source: 'dong-labels',
      layout: { visibility, 'icon-image': ['get', 'icon'], 'icon-padding': 1, 'icon-ignore-placement': true } }, before);
  }
  checkbox.addEventListener('change', toggle);
  map.on('style.load', install);
  map.once('remove', () => { checkbox.removeEventListener('change', toggle); map.off('style.load', install); });
  if (styleReady || map.isStyleLoaded()) install();
}
