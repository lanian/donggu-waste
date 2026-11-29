import { STATUS, api, btn, h, sessionOwner } from '../core.js';

export function nearbyRequests(rid, scoped = false) {
  const owner = sessionOwner();
  const path = scoped ? 'dong-work/requests/' : 'requests/';
  const link = scoped ? '#/dongs/' : '#/request/';
  const message = h('p', { class: 'muted small', role: 'status' });
  const list = h('ol');
  const card = h('details', { class: 'card' }, h('summary', {}, '주변 신청 조회'), message, list);
  let seq = 0;

  async function load() {
    const mine = ++seq, hash = location.hash;
    const current = () => card.isConnected && card.open && mine === seq && hash === location.hash && owner === sessionOwner();
    list.replaceChildren();
    if (!card.open) { message.replaceChildren(); return; }
    message.textContent = '저장된 배출 위치 주변의 신청을 찾는 중…';
    try {
      const result = await api(path + encodeURIComponent(rid) + '/nearby');
      if (!current()) return;
      if (!result.has_location) {
        message.textContent = '저장된 배출 위치가 없어 주변 신청을 조회할 수 없습니다.';
        return;
      }
      message.textContent = `저장된 배출 위치 기준 직선거리 ${result.radius_m}m 이내 · 미완료 ${result.total}건 · 가까운 순 최대 ${result.limit}건`;
      list.replaceChildren(...result.rows.map((row) => h('li', {},
        h('div', { class: 'row' }, h('strong', {}, `${row.distance_m}m`),
          h('a', { href: link + encodeURIComponent(row.id), target: '_blank', rel: 'noopener', title: '접수 상세를 새 창에서 열기' }, row.receipt_no),
          h('span', {}, row.address), h('span', { class: 'muted small' }, `${STATUS[row.status] || row.status} · ${row.planned_date || '예정일 없음'}`)))));
    } catch (error) {
      if (current()) message.replaceChildren(error.message + ' ', btn('다시 조회', load, 'small'));
    }
  }
  card.addEventListener('toggle', load);
  return card;
}
