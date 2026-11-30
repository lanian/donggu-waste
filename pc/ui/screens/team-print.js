import qrcode from '/web/vendor/qrcode.mjs';

const issue = document.getElementById('issue');
const printButton = document.getElementById('print');
const sheets = document.getElementById('team-sheets');
const status = document.getElementById('paper-status');
const includeNearby = document.createElement('input');
includeNearby.type = 'checkbox';
includeNearby.checked = true;
const nearbyOption = document.createElement('label');
nearbyOption.append(includeNearby, ' 팀 목록 QR에 주변 수거지 거리 포함 (이전 버전 휴대폰은 해제)');
issue.before(nearbyOption);
const includeRoute = document.createElement('input');
includeRoute.type = 'checkbox';
includeRoute.checked = true;
const routeOption = document.createElement('label');
routeOption.append(includeRoute, ' 수거 지도·하차/복귀 포함 (휴대폰 0.14.52 이하는 해제)');
issue.before(routeOption);
const attached = issue.hasAttribute('data-stamp');
let timer, deadline = 0, request;

function label(parent, tag, text) {
  const element = document.createElement(tag);
  element.textContent = text;
  parent.append(element);
  return element;
}

function qrFigure(parent, title, value, part) {
  const figure = document.createElement('figure');
  const qr = qrcode(0, 'M');
  qr.addData(value, part ? 'Alphanumeric' : 'Byte');
  qr.make();
  const svg = new DOMParser().parseFromString(qr.createSvgTag({ scalable: true }), 'image/svg+xml').documentElement;
  svg.setAttribute('role', 'img');
  svg.setAttribute('aria-label', title);
  if (part) svg.dataset.part = String(part);
  figure.append(svg);
  label(figure, 'figcaption', title);
  parent.append(figure);
}

function renderPack(pack) {
  const pages = document.createDocumentFragment();
  function page(title, instruction) {
    const section = document.createElement('section');
    section.className = 'team-sheet';
    label(section, 'h2', title);
    label(section, 'p', pack.crew + ' · ' + pack.work_date + ' · ' + pack.assign_ver + '차 · 수거 ' + pack.count + '곳');
    label(section, 'p', instruction);
    pages.append(section);
    return section;
  }
  qrFigure(page('수거팀 열쇠 쪽지', '휴대폰에서 [종이 배차표에서 목록 받기]를 누르고 이 열쇠를 먼저 읽으세요. 배차표와 따로 보관하세요.'), '열쇠 QR', pack.key_qr, 0);
  let grid;
  pack.frames.forEach((frame, index) => {
    if (index % 6 === 0) {
      const section = page('수거 배차표 · 팀 목록', '열쇠를 읽은 뒤 아래 목록 QR을 모두 읽고 팀·날짜·수거 건수를 확인하세요.');
      grid = document.createElement('div');
      grid.className = 'team-frames';
      section.append(grid);
    }
    qrFigure(grid, '목록 QR ' + (index + 1) + ' / ' + pack.frames.length, frame, index + 1);
  });
  sheets.replaceChildren(pages);
}

function clearPaper() {
  clearTimeout(timer);
  request?.abort();
  request = null;
  sheets.replaceChildren();
  printButton.disabled = !attached;
  issue.disabled = false;
  deadline = 0;
}
function checkDeadline() {
  if (deadline && Date.now() >= deadline) {
    clearPaper();
    status.textContent = '미리보기 시간이 끝났습니다. 인쇄하려면 다시 발급하세요.';
  }
}
window.addEventListener('pagehide', clearPaper);
window.addEventListener('focus', checkDeadline);
window.addEventListener('beforeprint', checkDeadline);
function optionsChanged() {
  clearPaper();
  status.textContent = '선택한 방식으로 팀 목록 QR을 다시 발급하세요.';
}
includeNearby.addEventListener('change', optionsChanged);
includeRoute.addEventListener('change', optionsChanged);
if (!attached) printButton.addEventListener('click', () => { checkDeadline(); if (!printButton.disabled) window.print(); });
issue.addEventListener('click', async () => {
  if (issue.disabled) return;
  issue.disabled = true;
  printButton.disabled = true;
  const controller = request = new AbortController();
  status.textContent = '팀 목록을 준비하고 있습니다.';
  try {
    const body = { batch_id: issue.dataset.batch, include_nearby: includeNearby.checked, include_route: includeRoute.checked };
    if (attached) body.print_stamp = issue.dataset.stamp;
    const response = await fetch('/api/guest-work-lists', { method: 'POST', signal: controller.signal,
      headers: { 'X-DG-CSRF': '1', 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    const pack = await response.json();
    if (!response.ok) throw new Error(pack.error || '팀 목록을 발급하지 못했습니다.');
    if (controller.signal.aborted) return;
    renderPack(pack);
    printButton.disabled = false;
    printButton.focus();
    status.textContent = '인쇄할 준비가 되었습니다. 화면 미리보기는 5분 후 닫힙니다.';
    deadline = Date.now() + 5 * 60_000;
    timer = setTimeout(checkDeadline, 5 * 60_000);
  } catch (error) {
    if (controller.signal.aborted) return;
    clearPaper();
    status.textContent = error.message || '팀 목록을 발급하지 못했습니다. 다시 시도하세요.';
  }
});
