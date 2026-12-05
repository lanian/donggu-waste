// 여러 화면이 함께 쓰는 부품: 품목 고르기(현장 추가·접수 등록)·앱 설치 안내.
import * as NAV from './nav.js';
import * as P from './proto.js';
import * as S from './store.js';
import { qtyText, searchFees, won } from './fees.js';
import { addEvent, btn, camera, commit, go, h, isIOS, launchApp, lineFromRow, quantityValue, render, sheet, st, toast, ui } from './core.js';

let photoViewerController = null;
// 사진은 열 때만 읽고, 닫거나 화면을 벗어나면 임시 URL을 해제한다.
export async function viewPhoto(detail, readBytes, current) {
  if (!current() || photoViewerController) return;
  const owner = st, route = location.hash, controller = new AbortController();
  photoViewerController = controller;
  let imageUrl = null, generation = 0;
  const image = h('img', { alt: detail, hidden: true });
  const stage = h('div', { class: 'photo-view-stage' }, image);
  const message = h('p', { class: 'small', role: 'status' });
  const retry = btn('사진 다시 불러오기', () => load(), 'opt', { hidden: true });
  const zoom = btn('확대', () => {
    const expanded = stage.classList.toggle('zoomed');
    zoom.textContent = expanded ? '맞춤 보기' : '확대'; zoom.setAttribute('aria-pressed', String(expanded));
  }, 'opt', { 'aria-pressed': 'false', disabled: true });
  const body = h('div', { class: 'photo-viewer' }, h('p', { class: 'small' }, detail), stage, message,
    h('div', { class: 'grid2 photo-view-tools' }, zoom, retry));
  const owned = () => st === owner && S.isUnlocked() && location.hash === route && current();
  const active = () => owned() && body.isConnected && !controller.signal.aborted;
  const releaseUrl = () => { if (imageUrl) URL.revokeObjectURL(imageUrl); imageUrl = null; image.removeAttribute('src'); };
  const load = async () => {
    if (!active()) return;
    const mine = ++generation;
    releaseUrl(); image.hidden = true; zoom.disabled = true; retry.hidden = true;
    stage.classList.remove('zoomed'); zoom.textContent = '확대'; zoom.setAttribute('aria-pressed', 'false');
    message.textContent = '사진을 불러오는 중…'; message.className = 'small';
    try {
      const bytes = await readBytes();
      if (mine !== generation || !active()) return;
      if (!bytes) throw new Error('사진 파일이 이 휴대폰에 없습니다. 사진 기록은 유지됩니다.');
      imageUrl = URL.createObjectURL(new Blob([bytes], { type: 'image/jpeg' })); image.src = imageUrl;
      await image.decode();
      if (mine !== generation || !active()) return;
      image.hidden = false; zoom.disabled = false; message.textContent = '확대하면 사진을 밀어 자세히 볼 수 있습니다.';
    } catch (error) {
      if (mine !== generation || !active()) return;
      releaseUrl(); message.textContent = error?.message?.includes('사진 파일') ? error.message : '사진을 불러오지 못했습니다. 다시 시도해 주세요.';
      message.className = 'small err'; retry.hidden = false;
    }
  };
  const leave = () => controller.abort();
  addEventListener('hashchange', leave);
  addEventListener('pagehide', leave);
  const observer = new MutationObserver(() => { if (!owned()) leave(); });
  observer.observe(document.body, { childList: true, subtree: true });
  try {
    const closed = sheet({ title: '현장 사진 크게 보기', body, cancel: '사진 닫기', signal: controller.signal });
    body.closest('dialog')?.classList.add('photo-sheet');
    load(); await closed;
  } finally {
    generation++; controller.abort(); observer.disconnect(); releaseUrl();
    removeEventListener('hashchange', leave); removeEventListener('pagehide', leave);
    if (photoViewerController === controller) photoViewerController = null;
  }
}

export function sameDisposalAddress(a, b) {
  const clean = (s) => (s || '').normalize('NFC').trim().replace(/\s+/g, ' ');
  const address = clean(a.address);
  return !!address && address === clean(b.address) && (!a.dong || !b.dong || clean(a.dong) === clean(b.dong));
}

// 접수를 열거나 수거 기록을 작성하던 화면에서 그대로 펼쳐 본다.
export function nearbyPanel(read, focusVisit) {
  const body = h('div');
  const panel = h('details', {}, h('summary', {}, '주변 신청'), body);
  panel.addEventListener('toggle', () => {
    if (!panel.open || !panel.isConnected) return;
    const {rows, distances, fromQr, missing, readOnly, address} = read();
    const scope = readOnly ? '받은 팀 목록 · 처리 여부는 확인할 수 없습니다.' : '받은 팀 목록 중 수거 결과를 기록하거나 재확인할 곳입니다.';
    if (!distances && !address?.trim()) {
      body.replaceChildren(h('p', {class:'small'}, '이 수거지의 위치와 배출 주소가 없어 주변 신청을 확인할 수 없습니다.'));
      return;
    }
    let method = '이 수거지의 거리 정보가 없어 같은 배출 주소에 접수된 건을 최대 10곳 표시합니다.';
    if (distances) method = fromQr ? '직선 500m 이내 · QR 발급 때 가까운 10곳 중 표시합니다.' :
      '이 수거지에서 직선 500m 이내 · 가까운 순 최대 10곳';
    body.replaceChildren(h('p', {class:'small'}, scope), h('p', {class:'small'}, method));
    if (rows.length) {
      body.append(h('ul', {class:'list'}, ...rows.map(({stop, metres}) => {
        const label = stop.seq + '번 · ' + (stop.address || stop.dong || '주소 미입력');
        return h('li', {}, focusVisit ? btn(label, () => focusVisit(stop.seq), 'ghost') : h('strong', {}, label),
          distances ? ' · ' + Math.round(metres) + 'm' : '');
      })));
    } else {
      const empty = fromQr ? '받은 주변 후보 중 표시할 곳이 없습니다.' : '반경 안에 표시할 다른 신청이 없습니다.';
      body.append(h('p', {}, distances ? empty : '같은 배출 주소의 다른 신청이 없습니다.'));
    }
    if (missing) body.append(h('p', {class:'small'}, '좌표 없는 수거지는 거리순 목록에서 제외합니다.'));
  });
  return panel;
}

// [길안내]: 설정에서 고른 지도 앱(기본 카카오맵)을 목적지 좌표로 연다. 넘기는 것은 좌표와 "N번 수거지"(반입지는 "반입지")뿐 —
// 이름·연락처·주소·접수번호는 넘기지 않는다(nav.js). 앱이 없으면(1.5초 안에 다른 앱으로 넘어가지 않으면) 웹 지도 또는 기본 지도 앱으로.
const NO_LOC = '위치 없음 — 위치 지정 필요';
/** stop: 기록을 남길 접수(반입지는 null — 접수 없는 팀 기록은 PC에서 충돌이 되므로 남기지 않음), loc: {lat, lon}, label: "N번 수거지"|"반입지" */
async function openNav(stop, loc, label) {
  if (!NAV.hasCoord(loc)) { toast(NO_LOC, 'bad'); return; }
  const u = NAV.navUrls(st.navApp || NAV.DEFAULT_NAV_APP, { lat: loc.lat, lon: loc.lon, label }, { ios: isIOS(), appname: location.origin });
  if (stop) await addEvent(stop, 'NAV_INTENT', { app: u.app });
  launchApp(u);
}
// 길안내 단추: 위치(좌표)가 없어도 꺼 두지 않는다(눌러도 반응 없는 것처럼 보임). 누르면 이유와 [지도에서 위치 정하기]를 보여 준다.
// 지도 앱에는 좌표와 "N번 수거지"만 넘기므로, 좌표 없이 주소를 지도 앱으로 보내지는 않는다.
const navBtn = (text, stop, loc, label, cls = '') => (NAV.hasCoord(loc)
  ? btn(text, () => openNav(stop, loc, label), 'nav-btn ' + cls, { 'aria-label': `${text} (${NAV.NAV_APPS[st.navApp] || NAV.NAV_APPS.kakao})` })
  : btn(text, () => noLocNav(stop), 'nav-btn no-loc ' + cls, { 'aria-label': `${text}: ${NO_LOC}` }));
async function noLocNav(stop) {
  const what = stop ? `${stop.seq}번 수거지` : '반입지';
  const r = await sheet({ title: `${what} 위치가 없습니다`,
    text: (stop ? 'PC 목록에 이 지점의 좌표가 없어 길안내를 열 수 없습니다. 지도에서 배출 위치를 정하면 바로 길안내할 수 있고, 정한 위치는 결과 보내기 때 PC로 갑니다.'
      : 'PC 목록에 반입지 좌표가 없습니다. 지도에서 반입지 위치를 한 번 정해 두면 이 휴대폰에서 계속 씁니다.') + (st.mapEnabled ? '' : ' (지도가 꺼져 있습니다 — 설정에서 지도를 켜 주세요.)'),
    choices: st.mapEnabled ? [{ label: '지도에서 위치 정하기', value: true, cls: 'primary' }] : [], cancel: '닫기' });
  if (r) go(stop ? `#/pick/${stop.request_id}` : '#/pick/unload');
}
const unloadLoc = (u) => (u && u.lat != null && u.lon != null ? { lat: u.lat, lon: u.lon } : st.unloadSite);
// 목록에 없는 품목은 "확인 대기"로만 담는다(0원 아님). 단가는 수수료표 행에서 가져오고 화면에서 바꾸지 않는다.
// '품목 담기' 화면(접수의 품목 담기, 지점의 현장 품목 추가): 위에 검색칸(고정), 결과마다 [+ 담기] / [− N +], 아래에 담은 요약과 [완료](고정).
// 여러 품목을 연달아 담기 쉽게: 담기 단추를 눌러도 검색칸 포커스(키보드)를 유지하고 검색어를 선택해 두어, 바로 다음 품목을 치면 바뀐다.
function pickScreen({ items, state: P, table, locked = new Set(), onChange = () => {}, onDone, doneLabel = () => '완료', title = '품목 담기', back = null, intro = null }) {
  const keep = { onmousedown: (e) => e.preventDefault() };  // 단추를 눌러도 검색칸 포커스(키보드) 유지
  const q = h('input', { type: 'search', class: 'search', value: P.q, placeholder: '소파·의자·ㅈㄹ로 찾기', autocomplete: 'off', enterkeyhint: 'search', 'aria-label': '품목 찾기' });
  const list = h('div', { class: 'pick-list' });
  const bar = h('div', { class: 'pick-sum', 'aria-live': 'polite' });
  const resultStatus = h('p', { class: 'small pick-results-status', role: 'status' });
  let resultLimit = 40;
  const showPicked = () => {
    if (P.q || P.cat !== 'PICKED') P.returnTo = { q: P.q || '', cat: P.cat === 'PICKED' ? (P.returnTo?.cat || 'FREQ') : (P.cat || 'FREQ') };
    P.cat = 'PICKED'; P.q = ''; q.value = ''; draw(); scrollTo(0, 0);
  };
  const returnToSearch = () => {
    P.q = P.returnTo?.q || ''; P.cat = P.returnTo?.cat || 'FREQ'; q.value = P.q; draw(); scrollTo(0, 0);
  };
  const basket = btn('', () => P.cat === 'PICKED' && !P.q ? returnToSearch() : showPicked(), 'ghost pick-basket');
  const lineOf = (rid) => items.find((x) => x.fee_rate_id === rid && !locked.has(x.line_id));
  const qtyOf = (rid) => items.filter((x) => x.fee_rate_id === rid).reduce((a, x) => a + x.qty, 0);
  const setLine = (l, n) => {
    if (!Number.isInteger(n) || n > 9999) { toast('수량은 1~9999 사이의 정수로 입력해 주세요.', 'bad'); return; }
    if (n <= 0) items.splice(items.indexOf(l), 1);
    else { l.qty = n; l.amount = l.price_status === 'CONFIRMED' ? l.unit_price * n : null; }
  };
  const setTotal = (r, total) => {
    const editable = lineOf(r.id);
    const fixed = qtyOf(r.id) - (editable?.qty || 0), n = total - fixed;
    if (n < 0 || n > 9999 || !Number.isInteger(n)) return;
    if (editable) setLine(editable, n);
    else if (n) {
      items.push(lineFromRow(r, n, table));
      st.feeUsage = { ...(st.feeUsage || {}), [r.id]: ((st.feeUsage || {})[r.id] || 0) + 1 };
    }
  };
  const bump = (r, d) => {
    const l = lineOf(r.id);
    if (!l && d > 0) { items.push(lineFromRow(r, 1, table)); st.feeUsage = { ...(st.feeUsage || {}), [r.id]: ((st.feeUsage || {})[r.id] || 0) + 1 }; }
    else if (l) setLine(l, l.qty + d);
    if (d > 0 && navigator.vibrate) navigator.vibrate(12);
    onChange(); draw(); redrawSheet();
    if (document.activeElement === q) q.select();  // 다음 품목을 치면 검색어가 바로 바뀌게
  };
  let redrawSheet = () => {};
  // 분류 → 품목 이름 단추 → (규격이 여러 개면) 규격 고르기 창. 글자를 치지 않고 눌러서 담는다.
  const CATS = [...new Set(table.rows.map((r) => r.category))];
  const catLabel = (c) => ({ 가전제품류: '가전', 가구류: '가구', 생활용품: '생활' })[c] || c;
  const openSpecs = async (cat, name, subset = null) => {
    const rows = subset || table.rows.filter((r) => r.category === cat && r.name === name);
    if (rows.length === 1) { bump(rows[0], 1); toast(`${name} ${rows[0].spec} — ${qtyText(qtyOf(rows[0].id), rows[0].unit_label)}`); return; }
    const box = h('div', { class: 'pick-list sheet-list' });
    redrawSheet = () => box.replaceChildren(...rows.map((r) => row(r, true)));
    redrawSheet();
    await sheet({ title: name, text: '규격을 골라 담으세요. 다 담았으면 [완료] 또는 바깥을 누르세요.', body: box, choices: [], cancel: '완료', cancelCls: 'primary big' });
    redrawSheet = () => {};
    draw();
  };
  const nameChips = (cat) => {
    const names = [...new Set(table.rows.filter((r) => r.category === cat).map((r) => r.name))];
    return h('div', { class: 'name-chips' }, ...names.map((nm) => {
      const variants = table.rows.filter((r) => r.category === cat && r.name === nm), ids = variants.map((r) => r.id);
      const n = ids.reduce((a2, id) => a2 + qtyOf(id), 0);
      const multi = ids.length > 1;
      const units = new Set(variants.map((r) => r.unit_label || '개')), unit = units.size === 1 ? [...units][0] : '';
      return btn([h('span', {}, nm), n ? h('b', { class: 'nc-n' }, n) : h('span', { class: 'nc-i', 'aria-hidden': 'true' }, multi ? '›' : '+')],
        () => openSpecs(cat, nm), 'name-chip' + (n ? ' on' : ''), { 'aria-label': `${nm}${n ? ` (${unit ? `${qtyText(n, unit)} 담김` : `담은 수량 ${n}`})` : ''}${multi ? ' 규격 고르기' : unit ? ` ${qtyText(1, unit)} 담기` : ' 바로 담기'}` });
    }));
  };
  const quickChoices = () => {
    const options = [], seen = new Set();
    const addChoice = (label, matches) => {
      const first = matches[0];
      if (!first) return;
      const key = JSON.stringify([first.category, first.name]);
      if (seen.has(key)) return;
      seen.add(key);
      options.push({ label, first, rows: matches.filter((r) => r.category === first.category && r.name === first.name) });
    };
    for (const label of ['소파', '장롱', '매트리스', '의자', '책상', '냉장고', '세탁기', '식탁']) addChoice(label, searchFees(table, label));
    for (const r of table.rows) {
      if (options.length >= 8) break;
      addChoice(r.name, table.rows.filter((x) => x.category === r.category && x.name === r.name));
    }
    return h('div', { class: 'name-chips pick-quick', role: 'group', 'aria-label': '빠른 품목 선택' }, ...options.map(({ label, first, rows }) =>
      btn(h('span', { class: 'pick-quick-copy' }, h('strong', {}, label), h('span', { class: 'pick-quick-meta' },
        `${label !== first.name ? first.name + ' · ' : ''}규격 ${rows.length}개`)),
      () => openSpecs(first.category, first.name, rows), 'name-chip', { 'aria-label': `${label} · ${first.name} · 규격 ${rows.length}개 고르기` })));
  };
  const ctl = (n, onMinus, onPlus, name, onSet, min = 1, max = 9999, unit = '', canReduce = true) => (n
    ? h('span', { class: 'pick-ctl', role: 'group', 'aria-label': `${name} 수량` }, btn('−', onMinus, 'step', { ...keep, 'aria-label': `${name} 빼기`, disabled: !canReduce }), quantityValue(n, onSet, min, max, `${name} 수량`, { unit }),
      unit ? h('span', { class: 'pick-unit', 'aria-hidden': 'true' }, unit) : null, btn('+', onPlus, 'step', { ...keep, 'aria-label': `${name} 더하기`, disabled: n >= max }))
    : btn('+ 담기', onPlus, 'opt pick-add', { ...keep, 'aria-label': `${name} 담기` }));
  // 즐겨찾기(☆): [자주 쓴] 맨 앞에 늘 나온다(이 휴대폰 안에서만)
  const toggleFav = async (rid) => {
    const fv = new Set(st.feeFavs || []);
    fv.has(rid) ? fv.delete(rid) : fv.add(rid);
    st.feeFavs = [...fv]; await commit(); draw();
  };
  const row = (r, specOnly = false) => {
    const n = qtyOf(r.id), name = `${r.name} ${r.spec}`.trim();
    const fixed = n - (lineOf(r.id)?.qty || 0);
    const fav = (st.feeFavs || []).includes(r.id);
    const confirmed = r.status === 'CONFIRMED' && r.price != null;
    return h('div', { class: 'pick-row' + (n ? ' on' : ''), 'data-fee-id': r.id },
      specOnly ? null : btn(fav ? '★' : '☆', () => toggleFav(r.id), 'star pick-star' + (fav ? ' on' : ''), { ...keep, 'aria-label': fav ? `${name} 즐겨찾기 해제` : `${name} 즐겨찾기` }),
      h('div', { class: 'pick-info' }, h('strong', {}, specOnly && r.spec ? r.spec : r.name),
        !specOnly && r.spec ? h('span', { class: 'pick-spec' }, r.spec) : null,
        h('span', { class: 'p' }, confirmed ? `${won(r.price)} / ${r.unit_label}` : '금액 확인 대기'),
        r.status === 'REVIEW' ? h('span', { class: 'p warnp' }, '규격 확인 필요') : null,
        n ? h('span', { class: 'pick-line-amount' }, confirmed ? `${qtyText(n, r.unit_label)} · ${won(r.price * n)}` : '금액 확인 대기') : null),
      ctl(n, () => bump(r, -1), () => bump(r, 1), name, (value) => { setTotal(r, value); onChange(); draw(); redrawSheet(); }, Math.max(1, fixed), fixed + 9999, r.unit_label, n > fixed));
  };
  const picked = () => items.map((l) => {
    const name = `${l.name} ${l.spec || ''}`.trim(), fixed = locked.has(l.line_id);
    const change = (n) => { setLine(l, n); onChange(); draw(); };
    return h('div', { class: 'pick-row on' },
      h('div', { class: 'pick-info' }, h('strong', {}, l.name), l.spec ? h('span', { class: 'pick-spec' }, l.spec) : null,
        h('span', { class: 'p' }, l.price_status === 'CONFIRMED' ? `${won(l.unit_price)} / ${l.unit_label}` : '금액 확인 대기'),
        h('span', { class: 'pick-line-amount' }, l.price_status === 'CONFIRMED' ? `${qtyText(l.qty, l.unit_label)} · ${won(l.unit_price * l.qty)}` : '금액 확인 대기'),
        fixed ? h('span', { class: 'p' }, '현장 기록이 있어 품목·수량 변경 불가') : null),
      fixed ? h('b', { class: 'pick-locked' }, qtyText(l.qty, l.unit_label)) : h('div', { class: 'pick-edit' },
        btn('삭제', () => change(0), 'ghost pick-remove', { 'aria-label': `${name} 품목 삭제` }),
        ctl(l.qty, () => change(l.qty - 1), () => change(l.qty + 1), name, change, 1, 9999, l.unit_label)));
  });
  const draw = () => {
    const out = [];
    drawTabs();
    if (!P.q) {
      const cat = P.cat || 'FREQ';
      if (cat === 'PICKED') {
        resultStatus.textContent = items.length ? '숫자를 누르면 수량을 직접 입력할 수 있습니다.' : '품목 검색으로 돌아가 물건을 담아 주세요.';
        out.push(...(items.length ? picked() : [h('p', { class: 'small' }, '아직 담은 품목이 없습니다.')]));
      } else if (cat === 'FREQ') {
        const favs = st.feeFavs || [], use = st.feeUsage || {};
        const ids = [...favs, ...Object.keys(use).sort((a, b) => use[b] - use[a]).filter((x) => !favs.includes(x))].slice(0, 15);
        const quick = ids.map((x) => table.rows.find((r) => r.id === x)).filter(Boolean);
        resultStatus.textContent = '물건과 규격을 확인해 담으세요. 숫자를 누르면 수량을 직접 입력합니다.';
        if (quick.length) out.push(h('h2', { class: 'section-label' }, '즐겨찾기·자주 쓴 품목'), ...quick.map((r) => row(r)));
        out.push(h('h2', { class: 'section-label' }, '물건 빠른 선택'), quickChoices());
      } else {
        resultStatus.textContent = `${catLabel(cat)} · 품목을 누르면 규격을 고를 수 있습니다.`;
        out.push(nameChips(cat));
      }
    } else {
      const matches = searchFees(table, P.q), rows = matches.slice(0, resultLimit);
      resultStatus.textContent = `검색 결과 ${matches.length}개${matches.length > rows.length ? ` · ${rows.length}개 표시` : ''} · 규격을 확인해 담으세요.`;
      out.push(...(rows.length ? rows.map((r) => row(r)) : [h('p', { class: 'small' }, '찾는 품목이 없습니다. 이름을 다르게 검색하거나 직접 입력하세요.'),
        btn('목록에 없는 품목 직접 입력', () => { free.open = true; freeName.value = P.q.trim(); freeName.focus(); }, 'big')]));
      if (matches.length > rows.length) out.push(btn(`검색 결과 더 보기 (${matches.length - rows.length}개 남음)`, () => { resultLimit += 40; draw(); }, 'big pick-more'));
    }
    list.replaceChildren(...out);
    const units = new Map();
    for (const item of items) { const unit = item.unit_label || '개'; units.set(unit, (units.get(unit) || 0) + item.qty); }
    const quantity = [...units].map(([unit, n]) => qtyText(n, unit)).join(' · ');
    const pend = items.filter((x) => x.price_status !== 'CONFIRMED').length;
    const sum = items.filter((x) => x.price_status === 'CONFIRMED').reduce((a, x) => a + x.unit_price * x.qty, 0);
    const money = pend ? `${pend < items.length ? `확정 소계 ${won(sum)} · ` : '금액 '}확인 대기 ${pend}종` : won(sum);
    bar.replaceChildren(...(items.length ? [h('span', {}, `${items.length}종 · ${quantity}`), h('span', { class: 'pick-sum-price' }, money)] : ['담은 품목 없음']));
    const inBasket = P.cat === 'PICKED' && !P.q;
    basket.textContent = inBasket ? '← 계속 찾기' : `담음 ${items.length}`;
    basket.setAttribute('aria-label', inBasket ? '품목 검색으로 돌아가기' : `담은 품목 ${items.length}종 확인`);
    basket.disabled = !inBasket && !items.length;
    if (typeof doneBtn !== 'undefined') doneBtn.textContent = doneLabel(items);
  };
  const tabs = h('div', { class: 'pick-tabs', role: 'group', 'aria-label': '품목 분류' });
  const drawTabs = () => {
    const cur = P.q ? null : (P.cat || 'FREQ');
    const n = items.length;
    // 담은 것이 있으면 [담음]에 개수 뱃지(테두리 색이 아니라 숫자로 알림)
    tabs.replaceChildren(...[['FREQ', '자주 쓴'], ...CATS.map((c) => [c, catLabel(c)]), ['PICKED', n ? ['담음 ', h('span', { class: 'badge ok' }, String(n))] : '담음']].map(([k, t]) =>
      btn(t, () => { if (k === 'PICKED') { showPicked(); return; } P.cat = k; P.q = ''; q.value = ''; draw(); scrollTo(0, 0); }, 'tab' + (cur === k ? ' on' : ''), { ...keep, 'aria-pressed': cur === k ? 'true' : 'false' })));
  };
  q.addEventListener('input', () => { P.q = q.value; resultLimit = 40; draw(); scrollTo(0, 0); });
  q.addEventListener('focus', () => q.select());
  const clear = btn('지우기', () => { P.q = ''; q.value = ''; draw(); q.focus(); }, 'ghost q-clear', { ...keep, 'aria-label': '검색어 지우기' });
  // 목록에 없는 품목: 금액 확인 대기로 담는다(0원 아님)
  const freeName = h('input', { type: 'text', class: 'search', placeholder: '품목 이름 (예: 안마기)', 'aria-label': '목록에 없는 품목 이름' });
  const unitSel = h('select', { 'aria-label': '단위' }, ...[['EA', '개'], ['PIECE', '쪽'], ['SET', '세트'], ['L20', '20ℓ당']].map(([v, t]) => h('option', { value: v }, t)));
  const free = h('details', { class: 'pick-free' }, h('summary', {}, '목록에 없는 품목'),
    h('p', { class: 'small' }, '단가를 정하지 않고 "확인 대기"로 담습니다. 0원으로 계산하지 않습니다.'),
    h('div', { class: 'qrow' }, freeName, unitSel),
    btn('확인 대기로 담기', () => {
      const name = freeName.value.trim();
      if (!name) return toast('품목 이름을 적어 주세요', 'bad');
      items.push({ line_id: crypto.randomUUID(), fee_rate_id: null, name, spec: '', unit: unitSel.value, unit_label: unitSel.selectedOptions[0].textContent, qty: 1, unit_price: null, amount: null, price_status: 'PENDING' });
      freeName.value = ''; onChange(); P.q = ''; q.value = ''; draw(); toast(`${name} — 확인 대기로 담음`);
    }, 'big'));
  const done = () => { P.q = ''; onDone(); };
  const doneBtn = btn(doneLabel(items), done, 'primary big');
  draw();
  return h('main', { class: 'pick-screen' },
    h('div', { class: 'pick-head' }, h('header', { class: 'bar pick-top' }, back ? btn(back.label, back.fn, 'ghost') : btn('← 완료', done, 'ghost'), h('h1', { class: 'bar-title' }, title), basket),
      h('div', { class: 'qrow' }, q, clear), tabs),
    intro, resultStatus, list, free,
    h('nav', { class: 'footbar pick-foot', 'aria-label': '담은 품목' }, bar, doneBtn),
    h('p', { class: 'small pick-table' }, `수수료표: ${table.label}`));
}

// ------------------------------------------------------------ 현장 품목 추가
// 이 웹 앱은 브라우저 탭에서도 그대로 동작하고 같은 자료를 쓴다(Android). 그래서 설치하지 않아도 '설치된 앱처럼' 보일 수 있어
// 지금 어디서 실행 중인지(브라우저 탭 / 설치한 앱)를 화면에 분명히 보여 주고, 설치할 수 있으면 설치 단추를 준다.
const runningAsApp = () => matchMedia('(display-mode: standalone)').matches || matchMedia('(display-mode: fullscreen)').matches
  || matchMedia('(display-mode: minimal-ui)').matches || navigator.standalone === true;
let installEvt = null;  // 브라우저가 설치를 제안할 수 있을 때만 생김(Android Chrome·Samsung 인터넷). 이미 설치돼 있으면 생기지 않음
addEventListener('beforeinstallprompt', (e) => {
  e.preventDefault(); installEvt = e;
  if (S.isUnlocked() && ['#/settings', '#/home', ''].includes(location.hash)) render();
});
addEventListener('appinstalled', () => { installEvt = null; toast('설치했습니다. 홈 화면의 "동구 수거"로 여세요'); if (S.isUnlocked() && location.hash === '#/settings') render(); });
// 같은 앱이 이 휴대폰에 설치돼 있는지(Android Chrome만 답함, 모르면 null)
async function appInstalled() {
  try { if (!navigator.getInstalledRelatedApps) return null; return (await navigator.getInstalledRelatedApps()).length > 0; } catch { return null; }
}
async function doInstall() {
  if (!installEvt) return;
  const e = installEvt; installEvt = null;
  try { await e.prompt(); const c = await e.userChoice; if (c && c.outcome !== 'accepted') toast('설치를 취소했습니다'); } catch {}
  render();
}
async function installCard() {
  if (runningAsApp()) return h('section', { class: 'card install-card' }, h('h3', {}, '앱 설치'),
    h('p', {}, '✓ 설치한 앱으로 실행 중입니다.'),
    h('p', { class: 'small' }, isIOS() ? '아이폰: 홈 화면 앱과 Safari는 자료를 따로 보관합니다. 업무는 이 앱에서만 하세요.' : '브라우저에서 같은 주소를 열어도 같은 자료가 보입니다. 업무는 이 앱으로 하세요.'));
  const inst = installEvt ? false : await appInstalled();
  return h('section', { class: 'card install-card callout info' }, h('h3', {}, '앱 설치 — 지금은 브라우저에서 실행 중'),
    h('p', { class: 'small' }, '브라우저 탭에서도 똑같이 동작하지만, 설치해 두면 홈 화면 아이콘으로 바로 열리고 주소창 없이 전체 화면으로 씁니다. ' + (isIOS() ? '' : '설치해도 자료는 그대로입니다(같은 자료를 씀).')),
    installEvt ? btn('홈 화면에 앱 설치', doInstall, 'primary big')
      : inst ? h('p', {}, '이 휴대폰에 이미 설치되어 있습니다. 홈 화면이나 앱 목록의 "동구 수거"로 여세요. 홈 화면 아이콘만 지웠다면 앱은 남아 있습니다(휴대폰 설정 → 애플리케이션에서 지울 수 있음).')
      : isIOS() ? h('p', {}, 'Safari 아래 공유 단추(□↑) → [홈 화면에 추가]. ', h('strong', {}, '아이폰은 Safari에서 쓰던 자료가 설치한 앱으로 옮겨 가지 않습니다'), ' — 보낼 기록을 먼저 보내고, 설치한 앱에서 PIN 설정·기기 등록을 새로 하세요.')
      : h('p', {}, '브라우저 메뉴(⋮)에서 [앱 설치] 또는 [홈 화면에 추가]를 누르세요. 메뉴에 [앱 열기]만 보이면 이미 설치된 것입니다.'));
}

// ------------------------------------------------------------ 도움말: 현장 처리 순서 (한 장, 고정 글)
// 자동 시험(가상 브라우저)으로는 확인할 수 없는 것을 수거팀이 이 휴대폰에서 눌러 보고 결과를 남긴다.
// 결과에는 개인정보가 없고(기기·브라우저 정보와 된다/안 된다/메모), [결과 복사]로 담당자에게 전달한다.
const CHECK_SPOT = { lat: 35.1462, lon: 126.9233 };  // 시험용 좌표(동구 부근 공공장소), 주민 위치 아님
const CHECKS = [
  ['install', '앱 설치', '홈 화면 아이콘으로 열리고, 설정 → 실행 위치가 "설치한 앱"으로 나오는지'],
  ['bio', '지문·얼굴 잠금 해제', '설정 → 잠금에서 등록하고, 잠근 뒤 지문·얼굴로 열리는지'],
  ['juso', '주소 검색(행안부)', '승인키를 넣은 뒤 아래 [시험]으로 검색이 되는지(브라우저가 막으면 안 됨)'],
  ['nav_kakao', '길안내: 카카오맵', '[시험]으로 카카오맵이 열리고 목적지가 맞는지(앱이 없으면 웹 지도)'],
  ['nav_tmap', '길안내: T맵', '[시험]으로 T맵이 열리는지'],
  ['nav_naver', '길안내: 네이버지도', '[시험]으로 네이버지도가 열리는지'],
  ['camera', '사진(카메라 다녀오기)', '[시험]으로 사진을 찍고 돌아왔을 때 사진이 남는지(앱이 다시 열리며 사라지면 "안 됨")'],
  ['qr', '목록 QR 받기', 'PC [QR 실측]으로 몇 초 만에 읽히는지(메모에 초)'],
  ['call', '전화·문자 앱', '지점 화면 [전화]·[문자]로 전화·문자 앱이 열리고, 돌아오면 그대로인지'],
];

export {
  CHECKS, CHECK_SPOT, NO_LOC, appInstalled, doInstall, installCard, installEvt, navBtn,
  noLocNav, openNav, pickScreen, runningAsApp, unloadLoc,
};
