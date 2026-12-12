// PC 화면: 목록 전송
import { api, boot, btn, chip, go, h, pagehead, post, routeEpoch, sessionOwner, toast, wrap } from '../core.js';
import { moveDay } from '../date_filters.js';

async function screenSend(batchArg) {
  const s = (screenSend.s ||= { date: boot.today });
  const date = h('input', { type: 'date', value: s.date });
  const selected = batchArg ? new Set(batchArg.split(',')) : null;
  const body = h('div');
  const includeOther = h('input', { type: 'checkbox' });
  const includeNearby = h('input', { type: 'checkbox', checked: true });
  const includeRoute = h('input', { type: 'checkbox', checked: true });
  const filter = h('label', { hidden: true }, includeOther, ' 배차 없는 팀·이전 목록 보기');
  let all = [], generation = 0, guest;
  includeNearby.addEventListener('change', () => guest?.abort());
  includeRoute.addEventListener('change', () => guest?.abort());
  async function showGuest(batch, button, workBadge, previousDay = false) {
    guest?.abort();
    const request = guest = new AbortController(), owner = sessionOwner(), epoch = routeEpoch, hash = location.hash;
    const current = () => !request.signal.aborted && button.isConnected && owner === sessionOwner() && epoch === routeEpoch && hash === location.hash;
    const watchScreen = new MutationObserver(() => { if (!current()) request.abort(); });
    try {
      const { showGuestQr } = await import('./guest-qr.js');
      if (!current()) return;
      const issueTime = Date.now();
      const pack = await api(workBadge ? 'guest-work-lists' : 'guest-lists',
        { method: 'POST', body: { batch_id: batch.id, include_nearby: includeNearby.checked,
          ...(workBadge ? { include_route: !previousDay && includeRoute.checked, ...(previousDay ? { previous_day: true } : {}) } : {}) },
          retry: !workBadge, signal: request.signal });
      if (!current()) return;
      if (workBadge) {
        batch.guest_work_issued = true;
        workBadge.hidden = false;
      }
      // 같은 메뉴를 다시 열어도 이전 화면의 QR은 닫는다.
      watchScreen.observe(document.getElementById('app'), { childList: true, subtree: true });
      await showGuestQr(pack, request.signal, issueTime, !!workBadge);
      if (current() && batch.guest_resend_needed) await load();
    } catch (error) {
      if (current()) throw error;
    } finally {
      watchScreen.disconnect();
      if (guest === request) guest = null;
      // 공통 wrap이 단추를 다시 켠 뒤 대화상자를 열었던 자리로 돌려준다.
      setTimeout(() => { if (current() && document.activeElement === document.body) button.focus(); }, 0);
    }
  }
  function render() {
    guest?.abort();
    const lastSent = new Map();
    for (const batch of all) {
      if (batch.bundles.length && !lastSent.has(batch.crew_id)) lastSent.set(batch.crew_id, batch);
    }
    // 이전 QR이 휴대폰에 남아 있으면 배차가 0곳이어도 새 목록으로 교체해야 한다.
    function needsCard(batch) {
      if (batch.crew_archived || batch.status !== 'ACTIVE') return false;
      if (batch.stops.length || batch.final_unload || (batch.guest_resend_needed && date.value >= boot.today)) return true;
      const sent = lastSent.get(batch.crew_id);
      const bundle = sent?.bundles[0];
      return !!bundle && (!bundle.receipt_confirmed_at || bundle.sent_stops !== false || !!sent.final_unload);
    }
    const current = all.filter(needsCard);
    filter.hidden = !!selected || current.length === all.length;
    const batches = selected ? all.filter((b) => b.status === 'ACTIVE' && selected.has(b.id))
      : includeOther.checked ? all : current;
    body.replaceChildren(...(batches.length ? batches.map((b) => {
      const last = b.bundles[0];
      const review = b.status === 'ACTIVE' && b.route_review_needed;
      const canSend = b.status === 'ACTIVE' && !b.crew_archived && !review;
      const past = b.previous_day || date.value < boot.today;
      const replaceGuest = canSend && !past && b.guest_resend_needed;
      const guestKinds = (b.guest_replacements || []).map(k => k === 'guest_list' ? '미등록폰 조회용 QR' : '현장 업무 QR').join('·');
      const previousDay = canSend && b.previous_day;
      const previousStops = previousDay ? b.stops.filter(x => x.planned_date === b.work_date && !['DONE','CANCELLED'].includes(x.status)) : [];
      const lateEntry = !b.previous_day_closed && previousStops.length > 0;
      const code = h('input', { placeholder: '휴대폰 화면의 수신 코드 (R-XXXX XXXX)', 'aria-label': '수신 코드', style: 'width:260px' });
      const msg = h('span', { class: 'msg' });
      const workBadge = chip('현장 업무 QR 발급됨', 'info');
      workBadge.hidden = !b.guest_work_issued;
      return h('div', { class: 'card' + (b.status !== 'ACTIVE' ? ' muted' : '') },
        h('div', { class: 'row', style: 'justify-content:space-between' },
          h('h2', {}, `${b.crew_name} · ${b.stops.length}곳 `, b.assign_ver > 1 ? h('span', { class: 'muted' }, `${b.assign_ver}차 목록 `) : null, b.crew_archived ? chip('보관된 팀') : b.status === 'ACTIVE' ? chip('현재', 'ok') : chip('이전 목록')),
          h('div', { class: 'row' },
          canSend && !past ? btn('현장 업무 QR', wrap((e) => showGuest(b, e.currentTarget, workBadge), msg), 'primary') : null,
          lateEntry ? btn('전일 수거 결과 QR', wrap((e) => showGuest(b, e.currentTarget, workBadge, true), msg), 'primary') : null,
          canSend && !past ? btn('팀 목록 QR 인쇄', () => window.open('/print/batch/' + b.id.slice(0, 8) + '?mode=team', 'dg-print')) : null,
          canSend && !past ? btn('미등록폰 조회용 QR', wrap((e) => showGuest(b, e.currentTarget), msg)) : null,
          b.status === 'ACTIVE' && !review ? btn('배차표 인쇄', () => window.open('/print/batch/' + b.id.slice(0, 8), 'dg-print'), 'small') : null,
          canSend && b.device_id ? h('span', { class: 'row' }, '등록폰', btn('QR 표시', wrap(async () => {
            const r = await post('bundles', { batch_id: b.id });
            window.open('/bundle/' + r.bundle_id.slice(0, 8), 'dg-qr', 'width=760,height=900');
            toast(`QR ${r.frames}장 (${r.count}건) 표시`); load();
          }, msg))) : null)),
        workBadge,
        review ? h('div', { class: 'notice bad', role: 'alert' },
          '접수 변경으로 배차표 인쇄와 QR 발급을 보류했습니다. 수거팀에 먼저 알리고 담당 동과 차량 한도를 확인한 뒤 노선을 다시 계산하고 확정하세요. ',
          h('a', { href: '#/dispatch?date=' + date.value }, '배정·노선 열기')) : null,
        canSend && past ? h('p', { class: 'muted small' }, '일반 현장 업무 QR과 조회용 QR은 오늘 이후 배차에서 발급할 수 있습니다.') : null,
        previousDay ? h('div', { class: 'notice info' },
          h('p', {}, lateEntry ? '어제 실제 수거한 건은 [전일 수거 결과 QR]로 입력해 PC에서 반영하세요. 오늘 방문할 건은 미수거 접수만 골라 일정을 옮기세요.' :
            b.previous_day_closed ? '전일 마감이 완료되었습니다. 수거 실적을 정정할 때에는 PC 접수 상세의 수거 처리를 확인하세요.' : '전일 배차에 입력할 수거지가 없습니다.'),
          h('a', { href: '#/dispatch?date=' + moveDay(b.work_date, 1) }, '오늘 배정·노선 열기')) : null,
        replaceGuest ? h('div', { class: 'notice', role: 'alert' },
          '이전에 발급한 목록이 바뀌었습니다. 수거팀에 전화로 변경을 알리고 ',
          guestKinds, '을 다시 발급해 ', b.stops.length || b.final_unload ? '새 목록' : '빈 목록',
          '으로 교체했는지 확인하세요.') : null,
        b.resend_needed && canSend && !replaceGuest ? h('div', { class: 'notice' }, '전송 뒤에 수정된 접수가 있습니다. QR을 다시 표시해 새 목록을 전달하세요. 급한 변경은 수거팀에 전화로 먼저 알리세요.') : null,
        b.final_unload ? h('p', { class: 'notice info small' }, [b.final_unload.eta, b.final_unload.label, '최종 하차 후 차고지 복귀'].filter(Boolean).join(' · ')) : null,
        b.status === 'ACTIVE' && !b.stops.length && !b.final_unload && needsCard(b) && !replaceGuest
          ? h('p', { class: 'notice info small' }, last?.sent_stops === false
            ? '빈 목록 QR을 표시했습니다. 휴대폰의 수신 코드를 확인하세요.'
            : '배차가 0곳입니다. 휴대폰에 이전 배차가 남지 않도록 빈 목록을 전달하세요.') : null,
        h('div', { class: 'stopchain', 'aria-label': '방문 순서' }, ...b.stops.map((x) => h('span', { class: 'node' }, h('b', {}, x.seq), x.name))),
        lateEntry ? h('details', {},
          h('summary', {}, '미수거 접수 일정 옮기기'),
          h('ul', {}, ...previousStops.map((x) => h('li', {}, x.seq + '번 · ' + (x.address || x.receipt_no) + ' ',
            btn('수거 일정 변경', wrap(async () => {
              const { postponeDlg } = await import('./dispatch.js');
              const result = await postponeDlg([x.request_id], x.dong, b.work_date, x.receipt_no + ' · ' + (x.address || '주소 미입력'), true);
              if (result?.changed) load();
            }, msg), 'small', { 'aria-label': x.seq + '번 수거 일정 변경' }))))) : null,
        last ? h('div', { class: 'row' }, last.receipt_confirmed_at ? chip('휴대폰 수신 확인됨', 'ok') : [chip('QR 표시함 · 수신 미확인', 'warn'), h('span', { class: 'muted small' }, '수신 코드(R-):')],
          last.receipt_confirmed_at ? null : code, last.receipt_confirmed_at ? null : btn('수신 확인', wrap(async () => { await post(`bundles/${last.id}/receipt`, { code: code.value }); toast('수신이 확인되었습니다'); load(); }, msg)), msg)
          : [b.device_id ? h('p', { class: 'muted' }, '등록폰 · ', h('span', {}, '아직 전송하지 않았습니다.')) : null, msg]);
    }) : [h('p', { class: 'muted' }, selected ? '전송할 변경 갱신본을 찾을 수 없습니다. 현재 배정을 확인하세요.' : all.length ? '이 날짜에 전송할 배차가 없습니다.' : '이 날짜의 배정이 없습니다. [배정·노선]에서 확정하세요.')]));
  }
  const load = wrap(async () => {
    guest?.abort();
    const request = ++generation;
    s.date = date.value;
    body.replaceChildren();
    filter.hidden = true;
    const result = await api('batches?date=' + encodeURIComponent(date.value) + '&for_send=1');
    if (request !== generation) return;
    all = result;
    render();
  });
  includeOther.addEventListener('change', render);
  const showAll = () => go('#/send?date=' + encodeURIComponent(date.value));
  date.addEventListener('change', selected ? showAll : load); load();
  date.setAttribute('aria-label', '수거일'); date.id = 'send-date';
  return h('div', {}, pagehead('목록 전송 (QR)'),
    selected ? h('div', { class: 'notice info row' }, '변경 팀의 최신 목록', btn('전체 팀 보기', showAll, 'small')) : null,
    h('div', { class: 'card searchbox', role: 'search', 'aria-label': '조회조건' }, h('div', { class: 'cond' }, h('label', { class: 'cond-l', for: 'send-date' }, '수거일'), h('div', { class: 'cond-v' }, date),
      h('span', { class: 'cond-l' }, '안내'), h('div', { class: 'cond-v wide2' }, h('span', { class: 'muted small' }, '수거팀은 기기 등록 없이 [현장 업무 QR]로 배차를 받아 기록합니다. 담당자는 [결과 가져오기]에서 현장 기록을 확인한 뒤 반영합니다. 열람만 할 때는 [미등록폰 조회용 QR]을 사용하세요.'))),
      h('label', {}, includeNearby, ' 화면 QR에 주변 수거지 거리 포함 (이전 버전 휴대폰은 해제)'),
      h('label', {}, includeRoute, ' 현장 업무 QR에 수거 지도·하차/복귀 포함 (휴대폰 0.14.52 이하는 해제)'), filter), body);
}

// ------------------------------------------------------------ 결과·사진 가져오기, 충돌함

export {
  screenSend,
};
